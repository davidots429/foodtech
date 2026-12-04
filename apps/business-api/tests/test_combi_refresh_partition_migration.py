import unittest
from decimal import Decimal
from unittest.mock import Mock

from boto3.dynamodb.types import TypeDeserializer
from botocore.exceptions import ClientError
from botocore.session import get_session
from botocore.validate import validate_parameters

from foodtech_business_api.assessment_aggregate import _hash
from foodtech_business_api.combi_refresh_keys import DEPENDENCY, DIRTY, refresh_partition
from foodtech_business_api.combi_refresh_partition_migration import legacy_refresh_page, move_legacy_row
from foodtech_business_api.cooking_store import Conflict, DynamoCookingStore, MemoryCookingStore, meal_aggregate_shard


MEAL = '00000000-0000-4000-8000-000000000001'
PK = f'SCOPE#USER#test-customer#COMBI_MEAL#{MEAL}'
AUTH = 'foodtech-auth-sessions-dev'


class RefreshPartitionMigrationTest(unittest.TestCase):
    def setUp(self):
        self.table = Mock()
        self.table.name = 'foodtech-cooking-jobs-dev'
        self.table.query.return_value = {'Items': []}
        self.client = Mock()
        self.dirty = {'pk': PK, 'sk': DIRTY, 'state': 'PENDING', 'version': Decimal(3), 'cursor': 'b' * 64}
        selection = {'meal_ids': [MEAL], 'menu': 'MACKEREL', 'equipment_size': 'MEDIUM_FIXED_RACK_10',
                     'recipe_version': 'synthetic', 'load_band': 'PARTIAL', 'load_rule_version': 'combi-quality-load-v1',
                     'period_start': '2026-12-03T00:00:00+00:00', 'period_end': '2026-12-04T00:00:00+00:00'}
        digest = _hash(selection)
        self.dep = {'pk': PK, 'sk': DEPENDENCY + digest, 'selection': selection, 'group_id': digest}

    def move(self, row, **overrides):
        kwargs = {'auth_table': AUTH, 'expected_epoch': 2, 'meal_version': 3}
        move_legacy_row(self.table, self.client, row=row, **{**kwargs, **overrides})

    def test_dirty_reset_and_exact_four_actions_are_atomic(self):
        self.move(self.dirty)
        call = self.client.transact_write_items.call_args.kwargs
        actions = call['TransactItems']
        auth, meta, put, delete = [next(iter(a.values())) for a in actions]
        self.assertEqual([next(iter(a)) for a in actions], ['ConditionCheck', 'ConditionCheck', 'Put', 'Delete'])
        self.assertEqual(auth['Key'], {'pk': {'S': 'USER#test-customer'}})
        self.assertIn('attribute_not_exists(deletion_lock_request)', auth['ConditionExpression'])
        self.assertEqual(meta['Key'], {'pk': {'S': PK}, 'sk': {'S': 'META'}})
        self.assertIn('#version = :version', meta['ConditionExpression'])
        self.assertEqual(put['ConditionExpression'], 'attribute_not_exists(pk)')
        actual = {k: TypeDeserializer().deserialize(v) for k, v in put['Item'].items()}
        self.assertEqual(actual, {'pk': refresh_partition(PK), 'sk': DIRTY, 'state': 'PENDING',
                                  'version': Decimal(3), 'aggregate_refresh_shard': meal_aggregate_shard(PK)})
        self.assertEqual(delete['Key'], {'pk': {'S': PK}, 'sk': {'S': DIRTY}})
        self.assertIn('attribute_not_exists(#a0)', delete['ConditionExpression'])
        self.assertIn('cursor', delete['ExpressionAttributeNames'].values())
        self.assertTrue(all(a.get('ReturnValuesOnConditionCheckFailure') == 'NONE' for a in (auth, meta, put, delete)))
        shape = get_session().get_service_model('dynamodb').operation_model('TransactWriteItems').input_shape
        validate_parameters(call, shape)
        self.assertTrue(self.table.query.call_args.kwargs['ConsistentRead'])

    def test_dependencies_move_before_dirty_and_preserve_selection(self):
        self.table.query.return_value = {'Items': [{'pk': PK, 'sk': self.dep['sk']}]}
        with self.assertRaises(Conflict):
            self.move(self.dirty)
        self.client.transact_write_items.assert_not_called()
        self.move(self.dep)
        put = self.client.transact_write_items.call_args.kwargs['TransactItems'][2]['Put']
        actual = {k: TypeDeserializer().deserialize(v) for k, v in put['Item'].items()}
        self.assertEqual(actual, {**self.dep, 'pk': refresh_partition(PK)})

    def test_bad_owner_version_digest_or_table_is_rejected_without_writes(self):
        unknown_rule = {**self.dep['selection'], 'load_rule_version': 'unknown'}
        invalid = {**self.dep, 'selection': unknown_rule, 'group_id': _hash(unknown_rule),
                   'sk': DEPENDENCY + _hash(unknown_rule)}
        for row, args in [
            (invalid, {}),
            (self.dirty, {'auth_table': 'foodtech-auth-sessions-prod'}),
            (self.dirty, {'meal_version': 4}),
            (self.dirty, {'expected_epoch': True}),
            ({**self.dirty, 'pk': PK.replace(MEAL, 'legacy')}, {}),
            ({**self.dirty, 'unexpected': True}, {}),
            ({**self.dep, 'selection': {'meal_ids': [MEAL], 'menu': 'RICE'}}, {}),
        ]:
            with self.subTest(row=row, args=args), self.assertRaises(ValueError):
                self.move(row, **args)
        self.client.transact_write_items.assert_not_called()

    def test_transaction_conflict_never_retries_or_overwrites(self):
        self.client.transact_write_items.side_effect = ClientError(
            {'Error': {'Code': 'TransactionCanceledException'}}, 'TransactWriteItems')
        with self.assertRaises(Conflict):
            self.move(self.dep)
        self.client.transact_write_items.assert_called_once()

    def test_legacy_rows_block_reads_even_when_the_new_keys_also_exist(self):
        store = MemoryCookingStore()
        derived = refresh_partition(PK)
        for row in (self.dirty, self.dep):
            store.items[PK, row['sk']] = row
            store.items[derived, row['sk']] = {**row, 'pk': derived}
        with self.assertRaises(Conflict):
            store.read_meal_aggregate_dirty(PK)
        with self.assertRaises(Conflict):
            store.list_meal_aggregate_dependencies(PK, 10, None)
        del store.items[PK, DIRTY]
        del store.items[PK, self.dep['sk']]
        self.assertEqual(store.read_meal_aggregate_dirty(PK)['pk'], derived)
        self.assertEqual(store.list_meal_aggregate_dependencies(PK, 10, None)['items'][0]['pk'], derived)

        dynamo = DynamoCookingStore.__new__(DynamoCookingStore)
        dynamo.table = self.table
        self.table.get_item.return_value = {'Item': {'pk': PK, 'sk': DIRTY}}
        self.table.query.return_value = {'Items': [{'pk': PK, 'sk': self.dep['sk']}]}
        with self.assertRaises(Conflict):
            dynamo.read_meal_aggregate_dirty(PK)
        with self.assertRaises(Conflict):
            dynamo.list_meal_aggregate_dependencies(PK, 10, None)
        self.table.get_item.assert_called_once_with(Key={'pk': PK, 'sk': DIRTY}, ConsistentRead=True,
                                                   ProjectionExpression='pk, sk')
        self.table.query.assert_called_once()

    def test_base_scan_keeps_unindexed_old_row_and_classifies_new_partition(self):
        next_key = {'pk': PK, 'sk': DIRTY}
        self.table.scan.return_value = {'Items': [self.dirty, {**self.dep, 'pk': refresh_partition(PK)}],
                                        'LastEvaluatedKey': next_key}
        self.assertEqual(legacy_refresh_page(self.table, limit=5), {'rows': [self.dirty], 'next_cursor': next_key})
        params = self.table.scan.call_args.kwargs
        self.assertTrue(params['ConsistentRead'])
        self.assertEqual(params['Limit'], 5)
        self.assertNotIn('IndexName', params)
        with self.assertRaises(ValueError):
            legacy_refresh_page(self.table, cursor=next_key)
        self.table.scan.return_value = {'Items': [None]}
        with self.assertRaises(ValueError):
            legacy_refresh_page(self.table)
