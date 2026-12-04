import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

from botocore.exceptions import ClientError
from foodtech_business_api.assessment_aggregate import _hash
from foodtech_business_api.cooking_store import meal_aggregate_shard
from foodtech_business_api.meal_deletion_residual import MealFinalResidualScan, MealResidualScan
from test_profile_deletion_inventory import Progress


class MealResidualTests(unittest.TestCase):
    def setUp(self):
        self.subject, self.request = str(uuid4()), str(uuid4())
        self.source = Mock(); self.source.name = 'cooking'; self.source.table_arn = 'arn:source'
        self.progress = Progress(); self.cipher = SimpleNamespace(source_table_arn='arn:source')
        self.progress.client = Mock()
        self.scan = MealResidualScan(source_table=self.source, progress_store=self.progress, cipher=self.cipher)
        self.scope = {'subject': self.subject, 'request_id': self.request, 'limit': 20}

    def test_orphan_record_stops_and_rechecks_same_scan_position(self):
        row = {'pk': f'SCOPE#USER#{self.subject}#COMBI_MEAL#orphan', 'sk': 'EVENT#1'}
        self.source.scan.side_effect = [{'Items': [row], 'ScannedCount': 1}, {'Items': [], 'ScannedCount': 1}]
        self.assertEqual(self.scan.observe_page(**self.scope), {'scan_complete': False, 'residual_found': True})
        with self.assertRaises(ValueError):
            self.scan.repair_one(**self.scope)
        self.assertEqual(self.scan.observe_page(**self.scope), {'scan_complete': True, 'residual_found': False})
        self.assertNotIn('ExclusiveStartKey', self.source.scan.call_args.kwargs)

    def test_final_scan_detects_meta(self):
        scan = MealFinalResidualScan(source_table=self.source, progress_store=self.progress, cipher=self.cipher)
        self.source.scan.return_value = {'Items': [
            {'pk': f'SCOPE#USER#{self.subject}#COMBI_MEAL#late', 'sk': 'META'}], 'ScannedCount': 1}
        self.assertEqual(scan.observe_page(**self.scope), {'scan_complete': False, 'residual_found': True})

    def test_final_scan_cannot_reuse_legacy_clean_checkpoint_or_hide_orphan_refresh(self):
        self.progress.items[(self.subject, self.request, 'MEAL_FINAL_RESIDUAL')] = {
            'checkpoint': json.dumps({'schema': 1, 'pages': 1, 'cursor': None,
                                      'complete': True, 'residual': False}).encode(),
            'version': 1, 'state': 'VERIFYING'}
        scan = MealFinalResidualScan(source_table=self.source, progress_store=self.progress, cipher=self.cipher)
        pk = f'SCOPE#USER#{self.subject}#COMBI_REFRESH#{uuid4()}'
        self.source.scan.return_value = {'Items': [{'pk': pk, 'sk': 'unexpected-derived-row'}], 'ScannedCount': 1}
        self.assertEqual(scan.observe_page(**self.scope), {'scan_complete': False, 'residual_found': True})
        filters = self.source.scan.call_args.kwargs['FilterExpression'].get_expression()['values']
        self.assertEqual(filters[1].get_expression()['values'][1], f'SCOPE#USER#{self.subject}#COMBI_REFRESH#')
        self.assertEqual(scan.repair_one(**self.scope), {'removed': False})
        self.source.get_item.assert_not_called()

    def test_exact_orphan_recovery_persists_dirty_cursor_until_a_clean_scan(self):
        scanner = MealFinalResidualScan(source_table=self.source, progress_store=self.progress, cipher=self.cipher)
        meal = str(uuid4())
        canonical_pk = f'SCOPE#USER#{self.subject}#COMBI_MEAL#{meal}'
        pk = f'SCOPE#USER#{self.subject}#COMBI_REFRESH#{meal}'
        selection = {'meal_ids': [meal], 'menu': 'RICE', 'equipment_size': 'MEDIUM_FIXED_RACK_10',
                      'recipe_version': 'test-v1', 'load_band': 'REFERENCE',
                      'period_start': '2026-11-01T00:00:00+00:00', 'period_end': '2026-12-01T00:00:00+00:00',
                      'load_rule_version': 'combi-quality-load-v1'}
        group = _hash(selection)
        for item in ({'pk': pk, 'sk': 'MEAL_AGGREGATE#DIRTY', 'state': 'PENDING',
                      'version': 3, 'aggregate_refresh_shard': meal_aggregate_shard(canonical_pk)},
                     {'pk': pk, 'sk': 'MEAL_AGGREGATE#DEP#' + group, 'group_id': group, 'selection': selection}):
            with self.subTest(sk=item['sk']):
                current_key = self.subject, self.request, scanner.DOMAIN
                self.progress.items.pop(current_key, None)
                projected = {'Items': [{'pk': pk, 'sk': item['sk']}], 'ScannedCount': 1}
                self.source.scan.side_effect = [projected, projected, {'Items': [], 'ScannedCount': 0}]
                self.source.get_item.return_value = {'Item': item}
                self.assertTrue(scanner.observe_page(**self.scope)['residual_found'])
                before = dict(self.progress.items[current_key])
                self.assertEqual(scanner.repair_one(**self.scope), {'removed': True})
                self.assertEqual(self.progress.items[current_key], before)
                actions = self.progress.client.transact_write_items.call_args.kwargs['TransactItems']
                self.assertEqual(actions[0]['ConditionCheck']['ExpressionAttributeValues'][':request'], {'S': self.request})
                self.assertEqual(actions[1]['ConditionCheck']['ExpressionAttributeValues'][':active'], {'S': 'DELETING'})
                self.assertIn('attribute_not_exists(reconciliation_hold_until)',
                              actions[1]['ConditionCheck']['ConditionExpression'])
                self.assertEqual(actions[2]['ConditionCheck']['Key'], {'pk': {'S': canonical_pk}, 'sk': {'S': 'META'}})
                self.assertEqual(actions[2]['ConditionCheck']['ConditionExpression'], 'attribute_not_exists(pk)')
                self.assertEqual(actions[3]['Delete']['Key'], {'pk': {'S': pk}, 'sk': {'S': item['sk']}})
                self.assertTrue(all(next(iter(action.values()))['ReturnValuesOnConditionCheckFailure'] == 'NONE'
                                    for action in actions))
                self.assertEqual(scanner.observe_page(**self.scope), {'scan_complete': True, 'residual_found': False})

    def test_bad_derived_payload_or_transaction_conflict_remains_dirty(self):
        scanner = MealFinalResidualScan(source_table=self.source, progress_store=self.progress, cipher=self.cipher)
        meal = str(uuid4())
        pk = f'SCOPE#USER#{self.subject}#COMBI_REFRESH#{meal}'
        key = {'pk': pk, 'sk': 'MEAL_AGGREGATE#DIRTY'}
        self.source.scan.return_value = {'Items': [key], 'ScannedCount': 1}
        self.assertTrue(scanner.observe_page(**self.scope)['residual_found'])
        valid = {**key, 'state': 'PENDING', 'version': 3,
                 'aggregate_refresh_shard': meal_aggregate_shard(f'SCOPE#USER#{self.subject}#COMBI_MEAL#{meal}')}
        self.source.get_item.return_value = {'Item': {**valid, 'unexpected': True}}
        self.assertEqual(scanner.repair_one(**self.scope), {'removed': False})
        self.progress.client.transact_write_items.assert_not_called()
        self.source.get_item.return_value = {'Item': valid}
        self.progress.client.transact_write_items.side_effect = ClientError(
            {'Error': {'Code': 'TransactionCanceledException'},
             'CancellationReasons': [{'Code': 'None'}, {'Code': 'None'}, {'Code': 'ConditionalCheckFailed'}]},
            'TransactWriteItems')
        self.assertEqual(scanner.repair_one(**self.scope), {'removed': False})
        self.assertTrue(scanner._checkpoint(self.subject, self.request)[0]['residual'])

    def test_wrong_scope_or_invalid_key_is_not_treated_as_clean(self):
        for pk in (f'SCOPE#USER#{uuid4()}#COMBI_MEAL#meal',
                   f'SCOPE#USER#{self.subject}#COMBI_MEAL#bad#suffix'):
            self.source.scan.return_value = {'Items': [{'pk': pk, 'sk': 'EVENT#1'}], 'ScannedCount': 1}
            with self.assertRaises(ValueError):
                self.scan.observe_page(**self.scope)
        self.assertFalse(self.progress.items)


if __name__ == '__main__':
    unittest.main()
