import copy
import unittest
from decimal import Decimal
from unittest.mock import Mock
from uuid import uuid4

import boto3
from botocore.stub import ANY, Stubber

from foodtech_business_api.auth_store import MemoryStore

from foodtech_business_api.account_withdrawal import (
    DISPATCH_STATE, GRACE_SECONDS, DynamoWithdrawalStore, WithdrawalConflict, withdrawal_change,
)


class WithdrawalTests(unittest.TestCase):
    def setUp(self):
        self.subject, self.request = str(uuid4()), str(uuid4())
        self.now = 1_800_000_000
        self.active = {'pk': f'USER#{self.subject}', 'epoch': 4, 'admin_blocked': True}

    def change(self, record, action, **overrides):
        args = dict(subject=self.subject, request_id=self.request, now=self.now, action=action)
        args.update(overrides)
        return withdrawal_change(record, **args)

    def pending(self):
        return {**self.active, **self.change(self.active, 'request')}

    def test_request_revokes_sessions_and_preserves_other_restrictions(self):
        pending = self.pending()
        self.assertEqual(pending['epoch'], 5)
        self.assertIs(pending['suspended'], True)
        self.assertIs(pending['admin_blocked'], True)
        self.assertEqual(pending['withdrawal_deadline'], self.now + 604800)
        self.assertIsNone(self.change(pending, 'request', now=self.now + 100))
        self.assertEqual(pending['withdrawal_requested_at'], self.now)
        with self.assertRaises(WithdrawalConflict):
            self.change(pending, 'request', request_id=str(uuid4()))

    def test_cancel_before_deadline_and_expire_at_deadline_are_exclusive(self):
        pending = self.pending()
        deadline = pending['withdrawal_deadline']
        canceled = {**pending, **self.change(pending, 'cancel', now=deadline - 1)}
        self.assertEqual((canceled['withdrawal_status'], canceled['epoch'], canceled['suspended']),
                         ('CANCELED', 6, False))
        self.assertTrue(canceled['admin_blocked'])
        self.assertIsNone(self.change(canceled, 'cancel', now=deadline))
        with self.assertRaises(WithdrawalConflict):
            self.change(canceled, 'expire', now=deadline)
        with self.assertRaises(WithdrawalConflict):
            self.change(pending, 'expire', now=deadline - 1)
        with self.assertRaises(WithdrawalConflict):
            self.change(pending, 'cancel', now=deadline)
        deleting = {**pending, **self.change(pending, 'expire', now=deadline)}
        self.assertEqual((deleting['withdrawal_status'], deleting['epoch'], deleting['suspended']),
                         ('DELETING', 6, True))
        self.assertIsNone(self.change(deleting, 'expire', now=deadline + 1))
        with self.assertRaises(WithdrawalConflict):
            self.change(deleting, 'cancel', now=deadline + 1)

    def test_missing_account_or_admin_suspension_cannot_be_recreated_or_canceled(self):
        for record in (None, {}, {**self.active, 'suspended': True},
                       {**self.active, 'deletion_lock_request': str(uuid4())}):
            with self.subTest(record=record), self.assertRaises(WithdrawalConflict):
                self.change(record, 'request')
        pending = self.pending()
        with self.assertRaises(WithdrawalConflict):
            self.change({**pending, 'epoch': pending['epoch'] + 1}, 'cancel')
        with self.assertRaises(WithdrawalConflict):
            self.change({**pending, 'deletion_lock_request': self.request}, 'cancel')

    def test_new_request_after_cancel_has_new_id_and_deadline(self):
        pending = self.pending()
        canceled = {**pending, **self.change(pending, 'cancel')}
        with self.assertRaises(WithdrawalConflict):
            self.change(canceled, 'request')
        new_id = str(uuid4())
        fresh = self.change(canceled, 'request', request_id=new_id, now=self.now + 10)
        self.assertEqual(fresh['withdrawal_deadline'], self.now + 10 + GRACE_SECONDS)
        self.assertEqual(fresh['withdrawal_request_id'], new_id)
        with self.assertRaises(WithdrawalConflict):
            self.change({**canceled, **fresh}, 'cancel')

    def test_corrupt_state_and_foreign_identity_fail_closed(self):
        pending = self.pending()
        for change in ({'epoch': True}, {'epoch': Decimal('1.5')}, {'epoch': Decimal('NaN')},
                       {'withdrawal_deadline': pending['withdrawal_deadline'] + 1},
                       {'withdrawal_requested_at': '1800000000'}, {'withdrawal_epoch': 0},
                       {'pk': f'USER#{uuid4()}'}):
            with self.subTest(change=change), self.assertRaises(WithdrawalConflict):
                self.change({**pending, **change}, 'cancel')
        for now in (True, -1, 1.5):
            with self.assertRaises(ValueError):
                self.change(self.active, 'request', now=now)

    def test_dynamo_transition_uses_strong_read_and_conditional_update(self):
        resource = boto3.resource('dynamodb', region_name='ap-southeast-2',
                                 aws_access_key_id='synthetic', aws_secret_access_key='synthetic')
        table = resource.Table('synthetic-auth')
        client = resource.meta.client
        captured = []
        # Capture native parameters before the resource marshals them.
        original_update = table.update_item
        def update(**kwargs):
            captured.append(copy.deepcopy(kwargs))
            return original_update(**kwargs)
        table.update_item = update
        with Stubber(client) as stub:
            stub.add_response('get_item', {'Item': {'pk': {'S': self.active['pk']}, 'epoch': {'N': '4'}}},
                              {'TableName': table.name, 'Key': {'pk': self.active['pk']}, 'ConsistentRead': True})
            stub.add_client_error('update_item', service_error_code='ConditionalCheckFailedException',
                                  expected_params={'TableName': table.name, 'Key': ANY,
                                      'UpdateExpression': ANY, 'ConditionExpression': ANY,
                                      'ExpressionAttributeNames': ANY, 'ExpressionAttributeValues': ANY,
                                      'ReturnValues': 'ALL_NEW'})
            with self.assertRaisesRegex(WithdrawalConflict, 'account changed'):
                DynamoWithdrawalStore(table=table).transition(subject=self.subject, request_id=self.request,
                    now=self.now, action='request')
            stub.assert_no_pending_responses()
        write = captured[0]
        self.assertIn('attribute_exists(pk)', write['ConditionExpression'])
        self.assertIn('#epoch = :observed_epoch', write['ConditionExpression'])
        self.assertIn('attribute_not_exists(deletion_lock_request)', write['ConditionExpression'])
        self.assertEqual(write['ExpressionAttributeValues'][':observed_epoch'], 4)
        for field in ('suspended', 'withdrawal_status', 'withdrawal_request_id', 'withdrawal_deadline'):
            self.assertIn(field, write['ExpressionAttributeNames'].values())

    def test_customer_scope_requires_epoch_and_cannot_expire_or_touch_deletion_lock(self):
        table = Mock()
        table.get_item.return_value = {'Item': self.pending()}
        store = DynamoWithdrawalStore(table=table, customer_scope=True)
        args = dict(subject=self.subject, request_id=self.request, now=self.now + 1)
        for action, epoch in (('cancel', None), ('expire', 5)):
            with self.assertRaises(WithdrawalConflict):
                store.transition(**args, action=action, expected_epoch=epoch)
        table.get_item.assert_not_called()

        table.get_item.return_value['Item']['deletion_lock_request'] = self.request
        with self.assertRaises(WithdrawalConflict):
            store.transition(**args, action='cancel', expected_epoch=5)
        table.update_item.assert_not_called()

        table.get_item.return_value = {'Item': {**self.pending(), DISPATCH_STATE: 'PENDING'}}
        canceled = store.transition(**args, action='cancel', expected_epoch=5)
        write = table.update_item.call_args.kwargs
        self.assertEqual(write['ReturnValues'], 'NONE')
        self.assertIn('#epoch = :observed_epoch', write['ConditionExpression'])
        self.assertEqual(write['ExpressionAttributeValues'][':observed_epoch'], 5)
        self.assertNotIn('deletion_lock_request', write['ConditionExpression'])
        self.assertNotIn('deletion_lock_request', write['ExpressionAttributeNames'].values())
        self.assertEqual((canceled['epoch'], canceled['withdrawal_status']), (6, 'CANCELED'))
        self.assertNotIn(DISPATCH_STATE, canceled)
        self.assertEqual(write['ExpressionAttributeNames']['#dispatch'], DISPATCH_STATE)
        self.assertIn(' REMOVE #dispatch', write['UpdateExpression'])
        self.assertIs(canceled['admin_blocked'], True)

    def test_customer_request_returns_deadline_and_never_requests_unrelated_attributes(self):
        table = Mock()
        table.get_item.return_value = {'Item': dict(self.active)}
        store = DynamoWithdrawalStore(table=table, customer_scope=True)
        pending = store.transition(subject=self.subject, request_id=self.request,
                                   now=self.now, action='request', expected_epoch=4)
        self.assertEqual(pending['withdrawal_deadline'], self.now + GRACE_SECONDS)
        self.assertEqual(pending['epoch'], 5)
        self.assertEqual(pending[DISPATCH_STATE], 'PENDING')
        request = table.update_item.call_args.kwargs
        self.assertEqual(request['ReturnValues'], 'NONE')
        self.assertIn(DISPATCH_STATE, request['ExpressionAttributeNames'].values())
        self.assertNotIn('withdrawal_expiry_trial_id', request['ExpressionAttributeNames'].values())
        self.assertNotIn('admin_blocked', request['ExpressionAttributeNames'].values())
        self.assertEqual(table.get_item.call_args.kwargs, {'Key': {'pk': self.active['pk']}, 'ConsistentRead': True})

    def test_customer_cancel_rejects_lock_writer_epoch_advance_after_read(self):
        class ConditionFailed(Exception):
            pass

        table = Mock()
        table.meta.client.exceptions.ConditionalCheckFailedException = ConditionFailed
        record = self.pending()
        table.get_item.return_value = {'Item': dict(record)}

        def racing_update(**request):
            record.update(epoch=record['epoch'] + 1, deletion_lock_request=self.request)
            if record['epoch'] != request['ExpressionAttributeValues'][':observed_epoch']:
                raise ConditionFailed
            self.fail('cancel can overwrite a newer deletion epoch')

        table.update_item.side_effect = racing_update
        with self.assertRaisesRegex(WithdrawalConflict, 'account changed'):
            DynamoWithdrawalStore(table=table, customer_scope=True).transition(
                subject=self.subject, request_id=self.request, now=self.now + 1,
                action='cancel', expected_epoch=5)
        self.assertEqual(record['withdrawal_status'], 'PENDING')
        self.assertIs(record['suspended'], True)

    def test_synthetic_expiry_binds_fixture_and_vault_in_write(self):
        vault_id = str(uuid4())
        record = {**self.pending(), 'withdrawal_expiry_trial_id': self.request, 'vault_id': vault_id}
        table = Mock()
        table.get_item.return_value = {'Item': record}
        table.update_item.return_value = {}
        store = DynamoWithdrawalStore(table=table)
        args = dict(subject=self.subject, request_id=self.request, now=record['withdrawal_deadline'],
                    action='expire', expected_epoch=record['epoch'])
        with self.assertRaises(WithdrawalConflict):
            store.transition(**args, synthetic_vault_id=str(uuid4()))
        table.update_item.assert_not_called()
        updated = store.transition(**args, synthetic_vault_id=vault_id)
        self.assertEqual(updated['withdrawal_status'], 'DELETING')
        self.assertEqual(table.get_item.call_args.kwargs, {"Key": {"pk": record["pk"]}, "ConsistentRead": True})
        write = table.update_item.call_args.kwargs
        self.assertEqual(write['ReturnValues'], 'NONE')
        self.assertIn('#trial = :trial', write['ConditionExpression'])
        self.assertIn('#trial_vault = :trial_vault', write['ConditionExpression'])
        self.assertEqual(write['ExpressionAttributeValues'][':trial'], self.request)
        self.assertEqual(write['ExpressionAttributeValues'][':trial_vault'], vault_id)
        self.assertNotIn(DISPATCH_STATE, write['ExpressionAttributeNames'].values())
        self.assertNotIn(DISPATCH_STATE, updated)

    def test_indexed_expiry_checks_marker_in_same_conditional_write(self):
        table = Mock()
        pending = self.pending()
        store = DynamoWithdrawalStore(table=table)
        args = dict(subject=self.subject, request_id=self.request, now=pending['withdrawal_deadline'],
                    action='expire', expected_epoch=pending['epoch'], indexed_only=True)
        for fields in ({}, {DISPATCH_STATE: 'DELETING'},
                       {DISPATCH_STATE: 'PENDING', 'synthetic_withdrawal_test': False},
                       {DISPATCH_STATE: 'PENDING', 'withdrawal_expiry_trial_id': self.request}):
            table.get_item.return_value = {'Item': {**pending, **fields}}
            with self.subTest(fields=fields), self.assertRaises(WithdrawalConflict):
                store.transition(**args)
        table.update_item.assert_not_called()
        table.get_item.return_value = {'Item': {**pending, DISPATCH_STATE: 'PENDING'}}
        updated = store.transition(**args)
        write = table.update_item.call_args.kwargs
        read = table.get_item.call_args.kwargs
        fields = ("pk", "epoch", "suspended", "withdrawal_status", "withdrawal_request_id",
                  "withdrawal_requested_at", "withdrawal_deadline", "withdrawal_epoch", "deletion_lock_request",
                  "withdrawal_dispatch_state", "withdrawal_expiry_trial_id", "synthetic_withdrawal_test")
        names = {f"#read{index}": field for index, field in enumerate(fields)}
        self.assertEqual(read, {"Key": {"pk": pending["pk"]}, "ConsistentRead": True,
                                "ProjectionExpression": ", ".join(names), "ExpressionAttributeNames": names})
        self.assertIn('#dispatch = :observed_dispatch', write['ConditionExpression'])
        self.assertIn('attribute_not_exists(#legacy_trial)', write['ConditionExpression'])
        self.assertIn('attribute_not_exists(#trial)', write['ConditionExpression'])
        self.assertEqual(write['ExpressionAttributeValues'][':observed_dispatch'], 'PENDING')
        self.assertEqual(updated[DISPATCH_STATE], 'DELETING')

    def test_unscoped_legacy_writers_do_not_create_an_index_marker(self):
        table = Mock()
        store = DynamoWithdrawalStore(table=table)
        args = dict(subject=self.subject, request_id=self.request, now=self.now)
        table.get_item.return_value = {'Item': {**self.active, 'synthetic_withdrawal_test': True}}
        table.update_item.return_value = {'Attributes': {}}
        self.assertIsNotNone(store.transition(**args, action='request'))
        write = table.update_item.call_args.kwargs
        self.assertEqual(write['ReturnValues'], 'ALL_NEW')
        self.assertNotIn(DISPATCH_STATE, write['ExpressionAttributeNames'].values())

        pending = self.pending()
        args['now'] = pending['withdrawal_deadline']
        table.get_item.return_value = {'Item': pending}
        store.transition(**args, action='expire')
        self.assertNotIn(DISPATCH_STATE, table.update_item.call_args.kwargs['ExpressionAttributeNames'].values())

        table.get_item.return_value = {'Item': {**pending, DISPATCH_STATE: 'PENDING'}}
        result = store.transition(**args, action='expire')
        write = table.update_item.call_args.kwargs
        self.assertEqual(write['ReturnValues'], 'NONE')
        self.assertEqual(result[DISPATCH_STATE], 'DELETING')
        marker, = [name for name, field in write['ExpressionAttributeNames'].items() if field == DISPATCH_STATE]
        marker_token = ':new' + marker.removeprefix('#new')
        self.assertEqual(write['ExpressionAttributeValues'][marker_token], 'DELETING')

    def test_customer_and_memory_fixture_rejection_and_new_request_after_legacy_cancel(self):
        table = Mock()
        dynamo = DynamoWithdrawalStore(table=table, customer_scope=True)
        memory = MemoryStore()
        args = dict(subject=self.subject, request_id=self.request, now=self.now,
                    action='request', expected_epoch=self.active['epoch'])
        for marker in ('withdrawal_expiry_trial_id', 'synthetic_withdrawal_test'):
            principal = {**self.active, marker: self.request}
            table.get_item.return_value = {'Item': principal}
            memory.principals[self.subject] = principal
            with self.assertRaises(WithdrawalConflict):
                dynamo.transition(**args)
            with self.assertRaises(WithdrawalConflict):
                memory.withdrawal_transition(**args)
        table.update_item.assert_not_called()

        principal = {**self.active, 'withdrawal_status': 'CANCELED', 'withdrawal_request_id': str(uuid4())}
        table.get_item.return_value = {'Item': principal}
        memory.principals[self.subject] = principal
        self.assertEqual(dynamo.transition(**args)[DISPATCH_STATE], 'PENDING')
        self.assertEqual(memory.withdrawal_transition(**args)[DISPATCH_STATE], 'PENDING')
        canceled = memory.withdrawal_transition(**{**args, 'action': 'cancel', 'expected_epoch': 5})
        self.assertNotIn(DISPATCH_STATE, canceled)


if __name__ == '__main__':
    unittest.main()
