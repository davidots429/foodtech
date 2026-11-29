import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from boto3.dynamodb.types import TypeSerializer
from foodtech_business_api.tier_store import DynamoTierStore, MemoryTierStore


class TierGuardTests(unittest.TestCase):
    def setUp(self):
        self.store = DynamoTierStore.__new__(DynamoTierStore)
        self.store.table = SimpleNamespace(name='tier')
        self.store.client = Mock()
        self.store.client.exceptions.TransactionCanceledException = type('Canceled', (Exception,), {})
        self.store.serializer = TypeSerializer()
        self.store.auth_table_name = 'auth'
        self.store.deletion_registry_table_name = 'deletion-registry'
        self.store.require_principal = False
        self.item = {'application_id': 'app', 'submitted_at': '2026-01-01',
                     'status': 'REQUESTED', 'version': 1}

    def test_submit_checks_epoch_and_lock(self):
        subject = str(uuid4())
        application_id = str(uuid4())
        item = {**self.item, 'subject': subject, 'application_id': application_id,
                'business_name': '합성 사업장', 'business_number_last4': '4680', 'tier': 'FREE'}
        self.store.require_principal = True
        self.store.submit(subject, item, 4)
        guard_op, current_op, history_op = self.store.client.transact_write_items.call_args.kwargs['TransactItems']
        guard = guard_op['ConditionCheck']
        self.assertEqual(guard['Key']['pk'], {'S': f'USER#{subject}'})
        self.assertEqual(guard['ExpressionAttributeValues'][':expected'], {'N': '4'})
        for required in ('attribute_exists(pk)', '#epoch = :expected', 'suspended', 'deletion_lock_request'):
            self.assertIn(required, guard['ConditionExpression'])
        current, history = current_op['Update'], history_op['Update']
        for update, sort_key in ((current, 'CURRENT'), (history, f'APPLICATION#{application_id}')):
            self.assertEqual(update['TableName'], 'tier')
            self.assertEqual(update['Key'], {'pk': {'S': f'TENANT#{subject}'}, 'sk': {'S': sort_key}})
            self.assertEqual(update['ExpressionAttributeValues'][':business_number_last4'], {'S': '4680'})
            self.assertEqual(update['ReturnValuesOnConditionCheckFailure'], 'NONE')
            fields = set(update['ExpressionAttributeNames'].values()) - {'pk'}
            expression = update['UpdateExpression']
            self.assertTrue(expression.startswith('SET '))
            self.assertEqual(set(expression.removeprefix('SET ').split(', ')),
                             {f'#{field} = :{field}' for field in fields})
            self.assertFalse(fields & {'reviewed_at', 'reviewed_by'})
        history_fields = set(history['ExpressionAttributeNames'].values())
        self.assertEqual(history_fields, {
            'pk', 'subject', 'application_id', 'business_name', 'business_number_last4', 'status', 'tier',
            'version', 'submitted_at',
        })
        self.assertEqual(set(current['ExpressionAttributeNames'].values()) - history_fields,
                         {'queue_status', 'queue_sort'})
        self.assertEqual(current['ExpressionAttributeValues'][':rejected'], {'S': 'REJECTED'})
        self.assertEqual(current['ConditionExpression'], 'attribute_not_exists(#pk) OR #status = :rejected')
        self.assertEqual(history['ConditionExpression'], 'attribute_not_exists(#pk)')

    def test_pending_resubmission_hides_the_previous_review(self):
        self.store.table = Mock()
        row = {'pk': 'TENANT#customer', 'sk': 'CURRENT', 'application_id': 'new',
               'status': 'REQUESTED', 'reviewed_by': 'old-reviewer', 'reviewed_at': 'old-date'}
        self.store.table.get_item.return_value = {'Item': row}
        self.assertEqual(self.store.current('customer'), {'application_id': 'new', 'status': 'REQUESTED'})
        self.assertEqual(row['reviewed_by'], 'old-reviewer')
        self.assertEqual(row['reviewed_at'], 'old-date')
        row.update(status='APPROVED_FOR_DEMO', reviewed_by='new-reviewer', reviewed_at='new-date')
        self.assertEqual(self.store.current('customer')['reviewed_by'], 'new-reviewer')

    def test_submit_rejects_admin_owned_fields_before_writing(self):
        with self.assertRaises(ValueError):
            self.store.submit('customer', {**self.item, 'reviewed_by': 'customer'})
        self.store.client.transact_write_items.assert_not_called()

    def test_review_checks_customer_and_admin_without_duplicate_keys(self):
        self.store.current = Mock(return_value=self.item)
        self.store.decide('customer', 'app', 'admin', 'REJECTED', 'now', 5)
        ops = self.store.client.transact_write_items.call_args.kwargs['TransactItems']
        self.assertEqual([op['ConditionCheck']['Key']['pk']['S'] for op in ops[:2]],
                         ['USER#customer', 'USER#admin'])
        self.assertEqual(ops[1]['ConditionCheck']['ExpressionAttributeValues'][':expected'], {'N': '5'})
        self.assertIn('admin_blocked', ops[1]['ConditionCheck']['ConditionExpression'])
        self.store.decide('customer', 'app', 'customer', 'REJECTED', 'now', 5)
        ops = self.store.client.transact_write_items.call_args.kwargs['TransactItems']
        self.assertEqual(len(ops), 3)
        self.assertEqual(ops[0]['ConditionCheck']['ExpressionAttributeValues'][':expected'], {'N': '5'})
        self.assertIn('admin_blocked', ops[0]['ConditionCheck']['ConditionExpression'])

    def test_missing_auth_config_fails_closed(self):
        self.store.auth_table_name = ''
        with self.assertRaises(ValueError):
            self.store.submit('customer', self.item)

    def test_initialized_mode_requires_principal_and_exact_epoch_for_submit_and_reviewer(self):
        self.store.require_principal = True
        self.store.submit('customer', self.item, 0)
        guard = self.store.client.transact_write_items.call_args.kwargs['TransactItems'][0]['ConditionCheck']
        self.assertIn('attribute_exists(pk)', guard['ConditionExpression'])
        self.assertNotIn('attribute_not_exists(#epoch)', guard['ConditionExpression'])
        self.assertNotIn(':zero', guard['ExpressionAttributeValues'])
        self.store.current = Mock(return_value=self.item)
        self.store.decide('customer', 'app', 'admin', 'REJECTED', 'now', 5)
        customer, reviewer = [op['ConditionCheck'] for op in self.store.client.transact_write_items.call_args.kwargs['TransactItems'][:2]]
        self.assertIn('attribute_exists(pk)', customer['ConditionExpression'])
        self.assertIn('#epoch >= :zero', customer['ConditionExpression'])
        self.assertIn('#epoch < :max', customer['ConditionExpression'])
        self.assertIn('attribute_exists(pk)', reviewer['ConditionExpression'])
        self.assertIn('admin_blocked', reviewer['ConditionExpression'])

    def test_initialized_mode_is_explicit_and_not_enabled_by_default(self):
        import os
        for enabled in ('false', 'true'):
            with patch.dict(os.environ, {'FOODTECH_PRINCIPAL_PROVISIONING_ENABLED': enabled}), \
                    patch('boto3.Session'):
                store = DynamoTierStore('tier')
                self.assertIs(store.require_principal, enabled == 'true')

    def test_inventory_is_scoped_key_only_and_paginated(self):
        store = MemoryTierStore()
        store.submit('alice', {**self.item, 'business_name': 'private'})
        store.decide('alice', 'app', 'admin', 'REJECTED', 'now')
        store.submit('bob', self.item)
        first = store.inventory_keys('alice', 2, None)
        second = store.inventory_keys('alice', 2, first['next_cursor'])
        self.assertEqual(first['keys'] + second['keys'], ['APPLICATION#app', 'CURRENT', 'REVIEW#app'])
        self.assertIsNone(second['next_cursor'])
        self.assertNotIn('private', repr(first))
        with self.assertRaises(ValueError):
            store.inventory_keys('alice#bob', 2, None)

    def test_dynamo_inventory_uses_consistent_tenant_partition(self):
        self.store.table = Mock()
        self.store.table.query.return_value = {
            'Items': [{'pk': 'TENANT#alice', 'sk': 'CURRENT'}],
            'LastEvaluatedKey': {'pk': 'TENANT#alice', 'sk': 'CURRENT'}}
        result = self.store.inventory_keys('alice', 1, 'APPLICATION#old')
        self.assertEqual(result, {'keys': ['CURRENT'], 'next_cursor': 'CURRENT'})
        args = self.store.table.query.call_args.kwargs
        self.assertTrue(args['ConsistentRead'])
        self.assertEqual(args['ProjectionExpression'], 'pk, sk')
        self.assertEqual(args['ExclusiveStartKey'], {'pk': 'TENANT#alice', 'sk': 'APPLICATION#old'})
        self.store.table.query.return_value['Items'][0]['pk'] = 'TENANT#bob'
        with self.assertRaises(ValueError):
            self.store.inventory_keys('alice', 1, None)

    def test_locked_application_candidates_are_bounded_and_owner_checked(self):
        self.store.table = Mock()
        self.store.table.name = 'tier'
        request = str(uuid4())
        self.store.table.query.return_value = {'Items': [{'pk': 'TENANT#alice', 'sk': 'APPLICATION#a',
            'application_id': 'a', 'submitted_at': '2026-01-01T00:00:00Z'}],
            'LastEvaluatedKey': {'pk': 'TENANT#alice', 'sk': 'APPLICATION#a'}}
        result = self.store.deletion_index_candidates('alice', request, 1)
        self.assertEqual(result, {'queue_sorts': ['2026-01-01T00:00:00Z#a'], 'next_cursor': 'APPLICATION#a'})
        args = self.store.table.query.call_args.kwargs
        self.assertTrue(args['ConsistentRead'])
        self.assertEqual(args['Limit'], 1)
        guard = self.store.client.transact_write_items.call_args.kwargs['TransactItems'][0]['ConditionCheck']
        self.assertEqual(guard['ExpressionAttributeValues'][':request'], {'S': request})
        self.store.table.query.return_value['Items'][0]['pk'] = 'TENANT#bob'
        with self.assertRaises(ValueError):
            self.store.deletion_index_candidates('alice', request, 1)
        with self.assertRaises(ValueError):
            self.store.deletion_index_candidates('alice', request, 1, 'OTHER#x')

    def test_index_observation_checks_owner_and_does_not_claim_completion(self):
        self.store.table = Mock()
        self.store.table.name = 'tier'
        request, sort = str(uuid4()), 'date#application'
        other = {'pk': 'TENANT#bob', 'sk': 'CURRENT', 'queue_status': 'REQUESTED', 'queue_sort': sort}
        own = {**other, 'pk': 'TENANT#alice'}
        cursor = {'pk': 'TENANT#bob', 'sk': 'CURRENT', 'queue_status': 'REQUESTED', 'queue_sort': sort}
        self.store.table.query.side_effect = [{'Items': [other], 'LastEvaluatedKey': cursor}, {'Items': [own]}]
        self.assertEqual(self.store.observe_pending_index('alice', request, sort), 'PRESENT')
        self.assertEqual(self.store.table.query.call_args.kwargs['ExclusiveStartKey'], cursor)
        self.store.table.query.side_effect = None
        self.store.table.query.return_value = {'Items': [other]}
        self.assertEqual(self.store.observe_pending_index('alice', request, sort), 'NOT_OBSERVED')
        self.store.table.query.return_value = {'Items': [other], 'LastEvaluatedKey': cursor}
        self.assertEqual(self.store.observe_pending_index('alice', request, sort), 'INCONCLUSIVE')
        self.store.table.query.return_value = {'Items': [{**other, 'queue_sort': 'wrong'}]}
        with self.assertRaises(ValueError):
            self.store.observe_pending_index('alice', request, sort)

    def test_delete_requires_exact_lock_and_targets_only_scoped_key(self):
        request = str(uuid4())
        self.store.delete_inventory_key('alice', request, 'CURRENT')
        operations = self.store.client.transact_write_items.call_args.kwargs['TransactItems']
        self.assertEqual(operations[0]['ConditionCheck']['ExpressionAttributeValues'][':request'], {'S': request})
        self.assertIn('suspended = :yes', operations[0]['ConditionCheck']['ConditionExpression'])
        self.assertEqual(operations[1]['ConditionCheck']['ExpressionAttributeValues'][':active'], {'S':'DELETING'})
        self.assertEqual(operations[2]['Delete']['Key'], {'pk': {'S': 'TENANT#alice'}, 'sk': {'S': 'CURRENT'}})
        for subject, request_id, key in [('alice', 'bad', 'CURRENT'), ('alice#bad', request, 'CURRENT'),
                                         ('alice', request, None), ('alice', request, '')]:
            with self.subTest(subject=subject, key=key), self.assertRaises(ValueError):
                self.store.delete_inventory_key(subject, request_id, key)

    def test_deletion_registry_must_be_separate_from_source_and_auth(self):
        for name in ('', 'auth', 'tier'):
            self.store.deletion_registry_table_name=name
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.store.delete_inventory_key('alice',str(uuid4()),'CURRENT')
        self.store.client.transact_write_items.assert_not_called()

    def test_page_retries_from_first_page_and_propagates_partial_failure(self):
        request = str(uuid4())
        self.store.inventory_keys = Mock(return_value={'keys': ['a', 'b'], 'next_cursor': 'b'})
        self.store.delete_inventory_key = Mock(side_effect=[None, RuntimeError('failed')])
        with self.assertRaises(RuntimeError):
            self.store.delete_inventory_page('alice', request, 2)
        self.store.inventory_keys.assert_called_once_with('alice', 2, None)
        self.assertEqual(self.store.delete_inventory_key.call_count, 2)
        self.store.delete_inventory_key = Mock()
        self.store.inventory_keys.return_value = {'keys': ['b'], 'next_cursor': None}
        self.assertEqual(self.store.delete_inventory_page('alice', request, 2), 1)
        self.assertEqual(self.store.inventory_keys.call_args.args, ('alice', 2, None))
        self.store.delete_inventory_key.assert_called_once_with('alice', request, 'b')

    def test_pending_excludes_stale_deleted_and_locked_index_entries(self):
        self.store.table, self.store.auth_table = Mock(), Mock()
        def indexed(subject, app):
            return {'pk': f'TENANT#{subject}', 'sk': 'CURRENT', 'subject': subject,
                    'application_id': app, 'status': 'REQUESTED'}
        rows = [indexed('deleted', 'old'), indexed('changed', 'old'), indexed('locked', 'a'),
                indexed('ok', 'a')]
        self.store.table.query.side_effect = [
            {'Items': rows[:2], 'LastEvaluatedKey': {'pk': 'TENANT#changed', 'sk': 'CURRENT'}},
            {'Items': rows[2:]}]
        def current(*, Key, ConsistentRead):
            self.assertTrue(ConsistentRead)
            who = Key['pk'].removeprefix('TENANT#')
            if who == 'deleted': return {}
            return {'Item': indexed(who, 'new' if who == 'changed' else 'a')}
        self.store.table.get_item.side_effect = current
        self.store.auth_table.get_item.side_effect = lambda **kw: {
            'Item': {'deletion_lock_request': 'locked'}} if kw['Key']['pk'] == 'USER#locked' else {}
        result = self.store.pending(2)
        self.assertEqual([item['subject'] for item in result], ['ok'])
        self.assertEqual(self.store.table.query.call_count, 2)
        for query in self.store.table.query.call_args_list:
            self.assertEqual(query.kwargs["Select"], "SPECIFIC_ATTRIBUTES")
            self.assertEqual(query.kwargs["ProjectionExpression"],
                             "pk, sk, subject, application_id")
        self.assertEqual(self.store.auth_table.get_item.call_count, 2)
        for request in self.store.auth_table.get_item.call_args_list:
            self.assertTrue(request.kwargs["ConsistentRead"])
            self.assertEqual(request.kwargs["ProjectionExpression"], "pk, #epoch, suspended, deletion_lock_request")
            self.assertEqual(request.kwargs["ExpressionAttributeNames"], {"#epoch": "epoch"})

    def test_pending_fails_closed_without_auth_table(self):
        self.store.auth_table = None
        with self.assertRaises(ValueError):
            self.store.pending()

    def test_initialized_pending_hides_missing_and_corrupt_principals(self):
        from decimal import Decimal
        self.store.require_principal = True
        self.store.table, self.store.auth_table = Mock(), Mock()
        row = {'pk': 'TENANT#customer', 'sk': 'CURRENT', 'subject': 'customer',
               'application_id': 'app', 'status': 'REQUESTED'}
        self.store.table.query.return_value = {'Items': [row]}
        self.store.table.get_item.return_value = {'Item': row}
        for principal in ({}, {'pk': 'USER#customer'}, {'pk': 'USER#other', 'epoch': 0},
                          *({'pk': 'USER#customer', 'epoch': epoch} for epoch in
                            (True, -1, '0', Decimal('NaN'), Decimal('Infinity'), Decimal('0.5'), 2**63))):
            with self.subTest(principal=principal):
                self.store.auth_table.get_item.return_value = {'Item': principal}
                self.assertEqual(self.store.pending(), [])
        self.store.auth_table.get_item.return_value = {'Item': {'pk': 'USER#customer', 'epoch': Decimal(0)}}
        self.assertEqual([item['subject'] for item in self.store.pending()], ['customer'])


if __name__ == '__main__':
    unittest.main()
