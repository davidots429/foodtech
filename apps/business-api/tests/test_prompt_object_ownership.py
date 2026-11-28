import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from foodtech_business_api.capsule_inventory import CapsuleInventory
from foodtech_business_api.capsule_writer import CapsuleWriter
from foodtech_business_api.prompt_object_ownership import (
    OwnedPromptPurgePlan, PromptObjectOwnership, PromptOwnerScope, PromptWritesInFlight,
)
from foodtech_business_api.prompt_object_purge import PromptObjectPurgePlan


class PromptOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.store = PromptObjectOwnership(self.client, account="123456789012", purpose="PROMPT")
        self.scope = PromptOwnerScope("PROMPT", "2026-11", "A" * 43)
        self.partition = "PROMPT_OWNER#PROMPT#2026-11#" + "A" * 43
        self.object_id = str(uuid4())
        self.sort_key = "OBJECT#" + self.object_id
        self.row = {"pk": {"S": self.partition}, "sk": {"S": self.sort_key}}
        self.reverse = {"pk": {"S": self.sort_key}, "sk": {"S": "OWNER"},
                        "owner_scope": {"S": self.partition}}
        self.page_query = self.client.get_paginator.return_value.paginate
        self.s3 = Mock()
        self.s3.meta.config.retries = {"total_max_attempts": 1}
        self.s3.meta.region_name = "ap-southeast-2"

    def prepare(self, *, scopes=None, max_pages=2):
        return self.store.prepare_purge(self.s3, scopes=(self.scope,) if scopes is None else scopes,
                                        max_pages=max_pages, max_objects=3, max_versions=7)

    def test_reservation_guards_auth_epoch_and_reverse_binding_atomically(self):
        self.store.reserve(scope=self.scope, object_id=self.object_id, subject="synthetic", auth_epoch=2)
        guard, reverse, forward = self.client.transact_write_items.call_args.kwargs["TransactItems"]
        self.assertEqual(guard["ConditionCheck"]["Key"], {"pk": {"S": "USER#synthetic"}})
        self.assertIn("attribute_not_exists(deletion_lock_request)", guard["ConditionCheck"]["ConditionExpression"])
        self.assertEqual(guard["ConditionCheck"]["ExpressionAttributeValues"][":epoch"], {"N": "2"})
        self.assertEqual(reverse["Update"]["ConditionExpression"],
                         "attribute_not_exists(pk)")
        self.assertEqual(reverse["Update"]["ExpressionAttributeValues"],
                         {":owner": {"S": self.partition}, ":pending": {"BOOL": True}})
        self.assertEqual(forward["Put"]["Item"], self.row)

    @patch("foodtech_business_api.prompt_object_ownership.prepare_prompt_object_purge")
    def test_passes_only_exact_objects_with_confirmed_reverse_binding(self, prepare):
        self.page_query.return_value = [{"Items": [], "LastEvaluatedKey": self.row}, {"Items": [self.row]}]
        self.client.get_item.return_value = {"Item": self.reverse}
        plan = self.prepare()
        self.assertIs(plan.objects, prepare.return_value)
        self.assertEqual(plan.owners, ((self.object_id, self.scope),))
        self.client.get_paginator.assert_called_once_with("query")
        self.assertEqual(self.page_query.call_args.kwargs["KeyConditionExpression"], "pk = :owner")
        self.assertTrue(self.page_query.call_args.kwargs["ConsistentRead"])
        self.client.get_item.assert_called_once_with(
            TableName=self.store.table, Key={"pk": self.reverse["pk"], "sk": self.reverse["sk"]}, ConsistentRead=True)
        prepare.assert_called_once_with(self.s3, owner="123456789012", object_ids=(self.object_id,),
                                        max_objects=3, max_versions=7)

    def test_missing_or_conflicting_binding_and_incomplete_inventory_fail_before_s3(self):
        self.page_query.return_value = [{"Items": [self.row]}]
        for response in ({}, {"Item": self.reverse | {"owner_scope": {"S": "different"}}}):
            self.client.get_item.return_value = response
            with self.assertRaisesRegex(ValueError, "inconsistent"):
                self.prepare()
        self.page_query.return_value = [{"Items": [], "LastEvaluatedKey": self.row}]
        with self.assertRaisesRegex(ValueError, "page limit"):
            self.prepare(max_pages=1)
        self.assertEqual(self.s3.mock_calls, [])

    def test_wider_or_noncanonical_scope_fails_before_dynamodb(self):
        for scopes in ((PromptOwnerScope("AUDIT", "2026-11", "A" * 43),),
                       (PromptOwnerScope("PROMPT", "2026-11", "A" * 42 + "B"),),
                       (self.scope, self.scope)):
            with self.assertRaises(ValueError):
                self.prepare(scopes=scopes)
        self.assertEqual(self.client.mock_calls, [])

    def frozen_plan(self):
        objects = PromptObjectPurgePlan("123456789012", (self.object_id,), 3, 7, frozenset())
        return OwnedPromptPurgePlan(objects, ((self.object_id, self.scope),))

    @patch("foodtech_business_api.prompt_object_ownership.purge_prompt_objects")
    def test_removes_both_bindings_only_after_s3_verification(self, purge):
        transactions = self.client.transact_get_items
        transactions.side_effect = [{"Responses": [{"Item": self.row}, {"Item": self.reverse}]},
                                    {"Responses": [{}, {}]}]

        def verify_objects(s3, plan):
            self.client.transact_write_items.assert_not_called()
            self.assertIs(s3, self.s3)
            self.assertEqual(plan.object_ids, (self.object_id,))
            return 8

        purge.side_effect = verify_objects
        self.assertEqual(self.store.purge(self.s3, self.frozen_plan()), 8)
        forward, reverse = self.client.transact_write_items.call_args.kwargs["TransactItems"]
        self.assertEqual(forward["Delete"]["Key"], self.row)
        self.assertEqual(reverse["Delete"]["ExpressionAttributeValues"], {":owner": {"S": self.partition}})
        self.assertEqual(transactions.call_count, 2)

    @patch("foodtech_business_api.prompt_object_ownership.purge_prompt_objects")
    @patch("foodtech_business_api.prompt_object_ownership.prepare_prompt_object_purge")
    def test_retry_checks_absent_pairs_and_refuses_leftover_objects(self, prepare, purge):
        self.client.transact_get_items.return_value = {"Responses": [{}, {}]}
        prepare.return_value.observed = (object(),)
        with self.assertRaisesRegex(ValueError, "remains after ownership removal"):
            self.store.purge(self.s3, self.frozen_plan())
        purge.assert_not_called()
        prepare.return_value.observed = ()
        purge.return_value = 4
        self.assertEqual(self.store.purge(self.s3, self.frozen_plan()), 4)
        self.client.transact_write_items.assert_not_called()

    @patch("foodtech_business_api.prompt_object_ownership.purge_prompt_objects")
    def test_neither_s3_nor_index_is_changed_on_half_missing_ownership(self, purge):
        self.client.transact_get_items.return_value = {"Responses": [{"Item": self.row}, {}]}
        with self.assertRaisesRegex(ValueError, "inconsistent"):
            self.store.purge(self.s3, self.frozen_plan())
        purge.assert_not_called()
        self.client.transact_write_items.assert_not_called()

    def test_successful_upload_settles_only_after_version_acknowledgement(self):
        key_arn = "arn:aws:kms:ap-southeast-2:123456789012:key/example"
        joined = Mock()
        joined.attach_mock(self.client.transact_write_items, "reserve")
        joined.attach_mock(self.s3.put_object, "upload")
        joined.attach_mock(self.client.update_item, "settle")
        self.s3.put_object.return_value = {"VersionId": "owned-version", "ResponseMetadata": {"RetryAttempts": 0}}
        object_id = self.store.write(self.s3, scope=self.scope, subject="synthetic", auth_epoch=2,
                                     payload=b"synthetic", max_bytes=20, key_arn=key_arn)
        self.assertEqual([call[0] for call in joined.mock_calls], ["reserve", "upload", "settle"])
        self.assertEqual(self.s3.put_object.call_args.kwargs["Key"], "objects/v1/" + object_id)
        self.assertEqual(self.s3.put_object.call_args.kwargs["IfNoneMatch"], "*")
        self.assertEqual(self.client.update_item.call_args.kwargs["UpdateExpression"], "REMOVE write_pending")

    def test_unknown_outcome_remains_pending_and_blocks_deletion_planning(self):
        self.s3.put_object.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.store.write(self.s3, scope=self.scope, subject="synthetic", auth_epoch=2,
                             payload=b"synthetic", max_bytes=20,
                             key_arn="arn:aws:kms:ap-southeast-2:123456789012:key/example")
        self.client.transact_write_items.assert_called_once()
        self.client.update_item.assert_not_called()
        self.s3.reset_mock()
        self.page_query.return_value = [{"Items": [self.row]}]
        self.client.get_item.return_value = {"Item": self.reverse | {"write_pending": {"BOOL": True}}}
        with self.assertRaises(PromptWritesInFlight):
            self.prepare()
        self.assertEqual(self.s3.mock_calls, [])

    def test_locked_auth_or_unacknowledged_reservation_never_calls_s3(self):
        self.client.transact_write_items.side_effect = RuntimeError("synthetic condition failure")
        with self.assertRaisesRegex(RuntimeError, "condition failure"):
            self.store.write(self.s3, scope=self.scope, subject="synthetic", auth_epoch=2,
                             payload=b"synthetic", max_bytes=20,
                             key_arn="arn:aws:kms:ap-southeast-2:123456789012:key/example")
        self.s3.put_object.assert_not_called()
        self.client.update_item.assert_not_called()

    def test_sdk_retry_configuration_cannot_leave_an_untracked_upload_attempt(self):
        self.s3.meta.config.retries = {"total_max_attempts": 3}
        with self.assertRaisesRegex(ValueError, "single-attempt"):
            self.store.write(self.s3, scope=self.scope, subject="synthetic", auth_epoch=2,
                             payload=b"synthetic", max_bytes=20,
                             key_arn="arn:aws:kms:ap-southeast-2:123456789012:key/example")
        self.client.transact_write_items.assert_not_called()
        self.s3.put_object.assert_not_called()

    def test_uses_the_same_entry_purpose_as_the_capsule_writer_and_inventory(self):
        purposes = frozenset({self.scope.purpose})
        writer = CapsuleWriter("synthetic-capsule", purposes, client=self.client)
        reader = CapsuleInventory(writer.table_name, purposes, client=self.client)
        self.assertIn(self.store.purpose, reader.allowed_purposes)
        self.assertEqual(self.scope.partition(self.store.purpose), self.partition)
        for purpose in ("prompt", "PROMPT#OTHER", "P" * 65):
            with self.assertRaises(ValueError):
                CapsuleWriter(writer.table_name, frozenset({purpose}), client=self.client)
            with self.assertRaises(ValueError):
                PromptObjectOwnership(self.client, account="123456789012", purpose=purpose)
