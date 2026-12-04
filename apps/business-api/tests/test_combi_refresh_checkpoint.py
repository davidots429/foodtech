import unittest
from unittest.mock import call, patch
from uuid import UUID

from fastapi import HTTPException

from foodtech_business_api.combi_refresh_keys import refresh_partition
from foodtech_business_api.assessment_aggregate import _hash
from foodtech_business_api.combi_quality_aggregate import refresh_pending_for_subject
from foodtech_business_api.cooking_store import Conflict, MemoryCookingStore
from foodtech_contracts.combi_quality_load import RULE_VERSION


class RefreshCheckpointTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = MemoryCookingStore()
        self.meal_id = UUID('00000000-0000-4000-8000-000000000001')
        self.pk = f'SCOPE#USER#customer#COMBI_MEAL#{self.meal_id}'
        self.create_meal(self.pk, self.meal_id)
        self.marker_key = (refresh_partition(self.pk), 'MEAL_AGGREGATE#DIRTY')
        self.store.items[self.marker_key] = {'pk': self.marker_key[0], 'sk': self.marker_key[1], 'version': 2, 'state': 'PENDING'}
        self.groups = sorted(
            (self.group(str(i)) for i in range(1, 1002)), key=lambda group: group['group_id'],
        )
        self.ids = [group['group_id'] for group in self.groups]

    def create_meal(self, pk, meal_id):
        self.store.create_meal(pk, [
            {'sk': 'META', 'version': 2, 'meal_batch_id': str(meal_id),
             'rice_cooking_job_id': 'rice', 'mode_transition_id': 'transition',
             'mackerel_cooking_job_id': 'fish', 'equipment_size': 'MEDIUM_FIXED_RACK_10'},
            {'sk': 'JOB#RICE#rice'}, {'sk': 'TRANSITION#transition'}, {'sk': 'JOB#MACKEREL#fish'},
        ])

    def group(self, recipe, *, menu='RICE', other_id=None):
        meal_ids = [self.meal_id] if other_id is None else [self.meal_id, other_id]
        selection = {'load_rule_version': RULE_VERSION, 'meal_ids': sorted(map(str, meal_ids)),
                     'menu': menu, 'equipment_size': 'MEDIUM_FIXED_RACK_10', 'recipe_version': recipe,
                     'load_band': 'PARTIAL', 'period_start': '2026-11-01T00:00:00+00:00',
                     'period_end': '2026-12-01T00:00:00+00:00'}
        return {'group_id': _hash(selection), 'selection': selection}

    async def page(self, _store, _subject, _meal_id, limit, cursor):
        groups = [group for group in self.groups if cursor is None or group['group_id'] > cursor]
        shown = groups[:limit]
        return {'items': shown, 'next_cursor': shown[-1]['group_id'] if len(groups) > limit else None}

    async def test_more_than_1000_groups_resume_without_repeating_completed_chunk(self):
        with (patch('foodtech_business_api.combi_quality_aggregate.list_meal_dependencies_for_subject',
                    side_effect=self.page),
              patch.object(self.store, 'read_meal', wraps=self.store.read_meal) as read,
              patch.object(self.store, 'save_meal_aggregate', wraps=self.store.save_meal_aggregate) as save):
            first = await refresh_pending_for_subject(self.store, 'customer', 0, self.meal_id)
            self.assertEqual(first, {'status': 'PARTIAL', 'refreshed_group_count': 1000, 'meal_version': 2})
            self.assertEqual(self.store.items[self.marker_key]['cursor'], self.ids[999])
            self.assertEqual(read.call_args_list, [call(self.pk)] * 2)
            second = await refresh_pending_for_subject(self.store, 'customer', 0, self.meal_id)
            self.assertEqual(second, {'status': 'REFRESHED', 'refreshed_group_count': 1, 'meal_version': 2})
            self.assertEqual(read.call_args_list, [call(self.pk)] * 4)
        self.assertEqual([args[2]['group_id'] for args, _ in save.call_args_list], self.ids)
        self.assertNotIn(self.marker_key, self.store.items)

    async def test_target_updated_before_initial_snapshot_does_not_save_any_result(self):
        self.groups = self.groups[:1]
        original_read = self.store.read_meal

        def advance_and_read(pk):
            meta = self.store.read_meta(self.pk)
            if meta['version'] == 2:
                self.store.advance_meal(self.pk, 2, {**meta, 'version': 3},
                                        {'sk': 'JOB#RICE#rice'}, {'sk': 'EVENT#3'})
            return original_read(pk)

        with (patch('foodtech_business_api.combi_quality_aggregate.list_meal_dependencies_for_subject',
                    side_effect=self.page),
              patch.object(self.store, 'read_meal', side_effect=advance_and_read) as read,
              patch.object(self.store, 'save_meal_aggregate') as save,
              self.assertRaises(HTTPException) as error):
            await refresh_pending_for_subject(self.store, 'customer', 0, self.meal_id)
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(read.call_args_list, [call(self.pk)] * 2)
        save.assert_not_called()
        self.assertEqual(self.store.items[self.marker_key]['version'], 3)
        self.assertNotIn('cursor', self.store.items[self.marker_key])

    async def test_cached_target_version_cannot_save_after_change_and_retry_rereads(self):
        other_id = UUID('00000000-0000-4000-8000-000000000002')
        other_pk = f'SCOPE#USER#customer#COMBI_MEAL#{other_id}'
        self.create_meal(other_pk, other_id)
        self.groups = sorted(
            (self.group(menu, menu=menu, other_id=other_id) for menu in ('RICE', 'MACKEREL')),
            key=lambda group: group['group_id'],
        )
        original_save = self.store.save_meal_aggregate
        result_groups = []

        def change_before_second_save(_pk, snapshots, record, subject, epoch):
            self.assertEqual((subject, epoch), ('customer', 0))
            self.assertEqual(snapshots, [(self.pk, 2), (other_pk, 2)])
            if result_groups:
                meta = self.store.read_meta(self.pk)
                self.store.advance_meal(self.pk, 2, {**meta, 'version': 3},
                                        {'sk': 'JOB#RICE#rice'}, {'sk': 'EVENT#3'})
            result = original_save(_pk, snapshots, record, subject, epoch)
            result_groups.append(result['group_id'])
            return result

        with (patch('foodtech_business_api.combi_quality_aggregate.list_meal_dependencies_for_subject',
                    side_effect=self.page),
              patch.object(self.store, 'read_meal', wraps=self.store.read_meal) as read):
            with (patch.object(self.store, 'save_meal_aggregate', side_effect=change_before_second_save),
                  self.assertRaises(HTTPException) as error):
                await refresh_pending_for_subject(self.store, 'customer', 0, self.meal_id)
            self.assertEqual(error.exception.status_code, 409)
            self.assertEqual(result_groups, [self.groups[0]['group_id']])
            self.assertEqual(self.store.items[self.marker_key]['version'], 3)
            self.assertNotIn('cursor', self.store.items[self.marker_key])
            self.assertEqual(read.call_args_list.count(call(self.pk)), 2)
            self.assertEqual(read.call_args_list.count(call(other_pk)), 4)

            with patch.object(self.store, 'save_meal_aggregate', wraps=original_save) as saved:
                retry = await refresh_pending_for_subject(self.store, 'customer', 0, self.meal_id)
            self.assertEqual(retry, {'status': 'REFRESHED', 'refreshed_group_count': 2, 'meal_version': 3})
            self.assertEqual(read.call_args_list.count(call(self.pk)), 4)
            self.assertEqual(read.call_args_list.count(call(other_pk)), 8)
            self.assertEqual({args[2]['selection']['menu'] for args, _ in saved.call_args_list}, {'RICE', 'MACKEREL'})
            self.assertTrue(all(args[1] == [(self.pk, 3), (other_pk, 2)] for args, _ in saved.call_args_list))

    async def test_newer_meal_version_prevents_stale_checkpoint(self):
        def changed_before_checkpoint(*args):
            self.store.items[(self.pk, 'META')]['version'] = 3
            self.store.items[self.marker_key]['version'] = 3
            raise Conflict
        with patch('foodtech_business_api.combi_quality_aggregate.list_meal_dependencies_for_subject', side_effect=self.page), \
             patch.object(self.store, 'checkpoint_meal_aggregate_dirty', side_effect=changed_before_checkpoint):
            with self.assertRaises(HTTPException) as error:
                await refresh_pending_for_subject(self.store, 'customer', 0, self.meal_id)
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(self.store.items[self.marker_key]['version'], 3)
        self.assertNotIn('cursor', self.store.items[self.marker_key])

    async def test_concurrent_progress_and_new_version_do_not_reuse_checkpoint(self):
        first, second = self.ids[49], self.ids[99]
        self.store.checkpoint_meal_aggregate_dirty(self.pk, 2, 'customer', 0, None, first)
        with self.assertRaises(Conflict):
            self.store.acknowledge_meal_aggregate_dirty(self.pk, 2, 'customer', 0, None)
        self.store.checkpoint_meal_aggregate_dirty(self.pk, 2, 'customer', 0, first, second)
        with self.assertRaises(Conflict):
            self.store.checkpoint_meal_aggregate_dirty(self.pk, 2, 'customer', 0, first, self.ids[149])
        meta = self.store.read_meta(self.pk)
        self.store.advance_meal(self.pk, 2, {**meta, 'version': 3},
                                {'sk': 'JOB#RICE#rice'}, {'sk': 'EVENT#3'})
        self.assertEqual(self.store.items[self.marker_key]['version'], 3)
        self.assertNotIn('cursor', self.store.items[self.marker_key])
        with self.assertRaises(Conflict):
            self.store.acknowledge_meal_aggregate_dirty(self.pk, 2, 'customer', 0, second)
