import copy
import time
import unittest
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import boto3
from botocore.exceptions import ReadTimeoutError
from botocore.stub import ANY, Stubber

from foodtech_business_api.account_withdrawal import withdrawal_change
from foodtech_business_api.guarded_deletion import VaultSnapshot
from foodtech_business_api.withdrawal_dispatch import (
    WithdrawalDispatcher, WithdrawalDueCandidate, WithdrawalScanCursor,
)


class WithdrawalDispatchTests(unittest.TestCase):
    def setUp(self):
        self.subject, self.request = str(uuid4()), str(uuid4())
        self.now = int(time.time())
        self.record = {'pk': f'USER#{self.subject}', 'epoch': 0}
        self.record.update(withdrawal_change(self.record, subject=self.subject, request_id=self.request,
            now=self.now - 604801, action='request'))
        self.table = SimpleNamespace(name='auth', get_item=self.read, scan=self.scan)
        self.identity = SimpleNamespace(auth_table='auth', vault_table='vault', capsule_table='capsule',
                                        resolve_deletion=self.resolve)
        self.deletion = SimpleNamespace(auth_table='auth', vault_table='vault', capsule_table='capsule',
                                       lock_and_register=self.lock)
        self.buffers, self.calls, self.scans = [], [], []
        self.fail = False
        self.after_commit_failure = False
        self.worker = WithdrawalDispatcher(auth_table=self.table, identity=self.identity,
            cipher=SimpleNamespace(seal=self.seal), deletion=self.deletion, clock=lambda: self.now)
        self.worker.withdrawal = SimpleNamespace(transition=self.transition)

    def read(self, **kwargs):
        self.assertTrue(kwargs['ConsistentRead'])
        return {'Item': copy.deepcopy(self.record)} if self.record else {}

    def scan(self, **kwargs):
        self.scans.append(kwargs)
        return {'Items': [{'pk': f'USER#{self.subject}', 'withdrawal_request_id': self.request}]}

    def transition(self, **kwargs):
        kwargs.pop('synthetic_vault_id', None)
        indexed = kwargs.pop('indexed_only', False)
        changes = withdrawal_change(self.record, **kwargs)
        if changes:
            self.record.update(changes)
            if indexed:
                self.record['withdrawal_dispatch_state'] = changes['withdrawal_status']
        return copy.deepcopy(self.record)

    def resolve(self, **kwargs):
        self.assertEqual(kwargs['withdrawal_request_id'], self.request)
        self.assertEqual(kwargs['expected_epoch'], self.record['epoch'])
        self.assertEqual(self.record['withdrawal_status'], 'DELETING')
        value = bytearray(b'synthetic-internal-identifier')
        self.buffers.append(value)
        return VaultSnapshot(self.subject, str(uuid4()), 1, 'A' * 43, 1, self.record['epoch'],
            self.request, self.record['withdrawal_requested_at'], self.record['withdrawal_deadline']), value

    def seal(self, request_id, user, locator):
        self.assertEqual(request_id, self.request)
        self.buffers.append(locator)
        return {'internal_user_id': b'synthetic-ciphertext', 'capsule_locator': b'synthetic-locator-ciphertext'}

    def lock(self, **kwargs):
        self.calls.append(kwargs)
        if self.after_commit_failure:
            self.record['deletion_lock_request'] = self.request
        if self.fail or self.after_commit_failure:
            raise ReadTimeoutError(endpoint_url='https://synthetic.invalid')

    def test_expiry_dispatch_locks_without_claiming_erasure_and_clears_buffers(self):
        self.table.get_item = Mock(side_effect=self.read)
        result = self.worker.step(subject=self.subject, request_id=self.request)
        self.assertEqual(result, {'state': 'LOCKED'})
        self.table.get_item.assert_called_once_with(Key={"pk": self.record["pk"]}, ConsistentRead=True)
        self.assertEqual(self.record['withdrawal_status'], 'DELETING')
        self.assertEqual(len(self.calls), 1)
        self.assertNotEqual(self.calls[0]['attempt_id'], self.request)
        self.assertTrue(all(not any(buffer) for buffer in self.buffers))
        self.assertNotIn('complete', result)

    def test_synthetic_fixture_must_match_before_expiry_and_lock(self):
        target = (str(uuid4()), 'B' * 43)
        self.record['vault_id'] = target[0]
        self.identity.client = Mock()
        resolve = self.identity.resolve_deletion
        self.worker.withdrawal.transition = Mock(side_effect=self.transition)
        kwargs = dict(subject=self.subject, request_id=self.request, synthetic_target=target)
        self.assertEqual(self.worker.step(**kwargs), {'state': 'STALE'})
        self.identity.client.get_item.assert_not_called()
        self.record['withdrawal_expiry_trial_id'] = self.request
        self.assertEqual(self.worker.step(subject=self.subject, request_id=self.request), {'state': 'STALE'})
        self.identity.client.get_item.assert_not_called()
        self.identity.client.get_item.return_value = {'Item': {'capsule_locator': {'S': 'C' * 43}}}
        self.assertEqual(self.worker.step(**kwargs), {'state': 'STALE'})
        self.worker.withdrawal.transition.assert_not_called()
        self.assertEqual(self.record['withdrawal_status'], 'PENDING')
        self.identity.client.get_item.return_value = {'Item': {'capsule_locator': {'S': target[1]}}}

        def resolve_target(**options):
            snapshot, internal_id = resolve(**options)
            return replace(snapshot, vault_id=target[0], capsule_locator=target[1]), internal_id

        self.identity.resolve_deletion = resolve_target
        self.assertEqual(self.worker.step(**kwargs), {'state': 'LOCKED'})
        self.assertEqual(self.worker.withdrawal.transition.call_args.kwargs['synthetic_vault_id'], target[0])
        self.assertTrue(self.calls[0]['synthetic_expiry'])
        self.assertTrue(all(not any(buffer) for buffer in self.buffers))

    def test_timeout_before_commit_can_retry_with_new_attempt(self):
        self.fail = True
        page = self.worker.scan_page()
        self.assertEqual(page['results'], [{'state': 'RECONCILIATION_REQUIRED'}])
        self.assertTrue(all(not any(buffer) for buffer in self.buffers))
        self.fail = False
        self.assertEqual(self.worker.step(subject=self.subject, request_id=self.request), {'state': 'LOCKED'})
        self.assertEqual(len(self.calls), 2)
        self.assertNotEqual(self.calls[0]['attempt_id'], self.calls[1]['attempt_id'])

    def test_uncertain_committed_lock_requires_independent_recovery(self):
        self.after_commit_failure = True
        self.assertEqual(self.worker.scan_page()['results'], [{'state': 'RECONCILIATION_REQUIRED'}])
        self.assertEqual(self.worker.step(subject=self.subject, request_id=self.request), {'state': 'RECOVERY_REQUIRED'})
        self.assertEqual(len(self.calls), 1)

    def test_cancelled_foreign_missing_and_future_requests_do_not_lock(self):
        self.assertEqual(self.worker.step(subject=self.subject, request_id=str(uuid4())), {'state': 'STALE'})
        self.record['withdrawal_deadline'] = self.now + 100
        self.assertEqual(self.worker.step(subject=self.subject, request_id=self.request), {'state': 'NOT_DUE'})
        self.record['withdrawal_status'] = 'CANCELED'
        self.assertEqual(self.worker.step(subject=self.subject, request_id=self.request), {'state': 'STALE'})
        self.record = None
        self.assertEqual(self.worker.step(subject=self.subject, request_id=self.request), {'state': 'STALE'})
        self.assertEqual(self.calls, [])

    def test_indexed_dispatch_rejects_stale_markers_and_both_trial_types(self):
        transition = Mock(side_effect=self.transition)
        self.worker.withdrawal.transition = transition
        args = dict(subject=self.subject, request_id=self.request, indexed_only=True)
        original = self.record
        for fields in ({}, {'withdrawal_dispatch_state': 'DELETING'},
                       {'withdrawal_dispatch_state': 'PENDING', 'synthetic_withdrawal_test': False},
                       {'withdrawal_dispatch_state': 'PENDING', 'withdrawal_expiry_trial_id': self.request}):
            self.record = {**original, **fields}
            with self.subTest(fields=fields):
                self.assertEqual(self.worker.step(**args), {'state': 'STALE'})
        transition.assert_not_called()
        self.assertEqual(self.calls, [])
        self.record = {**original, 'deletion_lock_request': self.request}
        self.assertEqual(self.worker.step(**args), {'state': 'RECOVERY_REQUIRED'})
        transition.assert_not_called()

    def test_due_pass_connects_index_to_regular_lock_path(self):
        self.table.get_item = Mock(side_effect=self.read)
        self.identity.resolve_deletion = Mock(side_effect=self.resolve)
        self.record['withdrawal_dispatch_state'] = 'PENDING'
        candidate = {'pk': self.record['pk'], 'withdrawal_request_id': self.request}
        self.table.query = Mock(side_effect=({'Items': []}, {'Items': [candidate]}))
        self.assertEqual(self.worker.dispatch_due_pass(),
                         {'counts': {'LOCKED': 1}, 'pages': 2, 'truncated': False})
        self.assertEqual(self.record['withdrawal_dispatch_state'], 'DELETING')
        self.assertEqual(len(self.calls), 1)
        fields = ("pk", "epoch", "withdrawal_status", "withdrawal_request_id", "withdrawal_deadline",
                  "deletion_lock_request", "withdrawal_dispatch_state", "withdrawal_expiry_trial_id",
                  "synthetic_withdrawal_test")
        names = {f"#read{index}": field for index, field in enumerate(fields)}
        self.table.get_item.assert_called_once_with(Key={"pk": self.record["pk"]}, ConsistentRead=True,
                                                    ProjectionExpression=", ".join(names),
                                                    ExpressionAttributeNames=names)
        self.identity.resolve_deletion.assert_called_once_with(
            authenticated_subject=self.subject, expected_epoch=self.record["epoch"],
            withdrawal_request_id=self.request, indexed_only=True)
        self.assertTrue(self.calls[0]['indexed_only'])
        self.assertNotIn('synthetic_expiry', self.calls[0])
        self.assertTrue(all(not any(buffer) for buffer in self.buffers))

    def test_due_query_projects_candidate_and_revalidates_on_primary_table(self):
        resource = boto3.resource('dynamodb', region_name='ap-southeast-2',
                                  aws_access_key_id='synthetic', aws_secret_access_key='synthetic')
        table = resource.Table('auth')
        self.worker.auth_table = table
        self.record['withdrawal_status'] = 'CANCELED'
        pk = f'USER#{self.subject}'
        with Stubber(resource.meta.client) as stub:
            stub.add_response('query', {
                'Items': [{'pk': {'S': pk}, 'withdrawal_request_id': {'S': self.request}},
                          {'pk': {'S': 'SESSION#synthetic'}, 'withdrawal_request_id': {'S': self.request}}],
                'LastEvaluatedKey': {'pk': {'S': pk}, 'withdrawal_dispatch_state': {'S': 'PENDING'},
                                     'withdrawal_deadline': {'N': str(self.now - 2)}},
            }, {'TableName': 'auth', 'IndexName': 'WithdrawalDue', 'Limit': 2, 'ScanIndexForward': True,
                'Select': 'SPECIFIC_ATTRIBUTES', 'ProjectionExpression': 'pk, withdrawal_request_id',
                'KeyConditionExpression': ANY})
            page = self.worker.discover_due_page(state='PENDING', limit=2)
            stub.assert_no_pending_responses()
        self.assertEqual(page['candidates'], [WithdrawalDueCandidate(self.subject, self.request)])
        self.assertEqual(page['blocked'], 1)
        self.assertNotIn(self.subject, repr(page))
        self.assertNotIn(self.request, repr(page))
        self.assertFalse(self.calls)
        self.assertFalse(self.scans)
        self.worker.auth_table = self.table
        match, = page['candidates']
        self.assertEqual(self.worker.step(subject=match.subject, request_id=match.request_id), {'state': 'STALE'})
        self.assertFalse(self.calls)

    def test_empty_due_page_preserves_scoped_cursor_and_original_cutoff(self):
        cutoff = self.now
        key = {'pk': 'USER#opaque-subject', 'withdrawal_dispatch_state': 'DELETING',
               'withdrawal_deadline': Decimal(self.now - 1)}
        self.table.query = Mock(side_effect=({'Items': [], 'LastEvaluatedKey': key}, {'Items': []}))
        page = self.worker.discover_due_page(state='DELETING')
        self.assertEqual(page['candidates'], [])
        self.assertEqual(page['blocked'], 0)
        cursor = page['next_cursor']
        self.assertNotIn('opaque-subject', repr(cursor))
        with self.assertRaises(ValueError):
            self.worker.discover_due_page(state='PENDING', cursor=cursor)
        with self.assertRaises(ValueError):
            self.worker.discover_due_page(state='DELETING', cursor=replace(cursor, table_name='other'))
        with self.assertRaises(ValueError):
            self.worker.discover_due_page(state='DELETING', cursor=replace(cursor, key={'pk': 'foreign'}))
        self.now += 30
        page = self.worker.discover_due_page(state='DELETING', cursor=cursor)
        self.assertEqual(page, {'candidates': [], 'blocked': 0, 'next_cursor': None})
        query = self.table.query.call_args.kwargs
        _, deadline = query['KeyConditionExpression'].get_expression()['values']
        self.assertEqual(deadline.get_expression()['values'][1], cutoff)
        self.assertEqual(query['ExclusiveStartKey'], key)
        self.assertNotIn('ConsistentRead', query)
        self.assertEqual(self.table.query.call_count, 2)

    def test_empty_scan_page_does_not_discard_sensitive_continuation(self):
        token = 'SESSION#synthetic-session-marker'
        self.table.scan = lambda **kwargs: {'Items': [], 'LastEvaluatedKey': {'pk': token}}
        result = self.worker.scan_page(limit=3)
        self.assertEqual(result['results'], [])
        self.assertNotIn(token, repr(result))
        cursor = result['next_cursor']
        self.table.scan = self.scan
        self.worker.scan_page(limit=3, cursor=cursor)
        self.assertEqual(self.scans[0]['ExclusiveStartKey'], {'pk': token})
        self.assertEqual(self.scans[0]['Limit'], 3)
        self.assertEqual(self.scans[0]['ProjectionExpression'], 'pk, withdrawal_request_id')
        with self.assertRaises(ValueError):
            self.worker.scan_page(cursor=WithdrawalScanCursor('other-auth', cursor.key))

    def test_mismatched_domains_and_invalid_candidate_fail_closed(self):
        self.identity.auth_table = 'other-auth'
        with self.assertRaises(ValueError):
            WithdrawalDispatcher(auth_table=self.table, identity=self.identity, cipher=None, deletion=self.deletion)
        self.table.scan = lambda **kwargs: {'Items': [{'pk': 'SESSION#sensitive', 'withdrawal_request_id': self.request}]}
        result = self.worker.scan_page()
        self.assertEqual(result['results'], [{'state': 'BLOCKED'}])
        self.assertEqual(self.calls, [])


if __name__ == '__main__':
    unittest.main()
