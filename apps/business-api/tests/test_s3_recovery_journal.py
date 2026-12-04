import copy
import json
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import boto3
from botocore.stub import Stubber
from boto3.dynamodb.types import TypeSerializer

from foodtech_business_api.deletion_checkpoint_cipher import SUITE
from foodtech_business_api.s3_recovery_journal import S3RecoveryJournal, S3RecoveryJournalConflict, s3_recovery_plan_digest
from foodtech_business_api.s3_restore_verification import (
    S3RecoveryPlan, S3RecoveryStep, S3RecoveryVersionMapping, S3RestoreInventory,
)


class S3RecoveryJournalTests(unittest.TestCase):
    def setUp(self):
        self.client = boto3.client("dynamodb", region_name="ap-southeast-2",
                                   aws_access_key_id="synthetic", aws_secret_access_key="synthetic")
        owner = "123456789012"
        self.table = f"arn:aws:dynamodb:ap-southeast-2:{owner}:table/foodtech-deletion-progress-dev"
        self.key = f"arn:aws:kms:ap-southeast-2:{owner}:key/progress"
        self.destination_key = f"arn:aws:kms:ap-southeast-2:{owner}:key/restored"
        self.sdk = Mock()
        self.sdk.encrypt.return_value = (b"encrypted-mapping", SimpleNamespace(algorithm=SUITE))
        self.journal = S3RecoveryJournal(client=self.client, table_arn=self.table, key_arn=self.key,
                                         kms_client=object(), sdk=self.sdk, providers=Mock())
        self.attempt = str(uuid4())
        self.plan = S3RecoveryPlan("source", "isolated", owner, "account/",
                                   datetime(2026, 11, 28, tzinfo=timezone.utc),
                                   (S3RecoveryStep("account/private", "source-version", False),))
        self.mapping = S3RecoveryVersionMapping("account/private", "source-version", "destination-version")
        self.calls = {}
        for api in ("PutItem", "TransactWriteItems", "UpdateItem"):
            self.calls[api] = []
            self.client.meta.events.register("before-parameter-build.dynamodb." + api,
                lambda params, api=api, **_: self.calls[api].append(copy.deepcopy(params)))

    def replay(self, plan=None, attempt=None):
        return self.journal.replay(object(), plan=plan or self.plan, attempt_id=attempt or self.attempt,
                                   restored_kms_key=self.destination_key)

    def run_one(self, _s3, *, plan, restored_kms_key, claim_destination, record_mapping):
        claim_destination(plan)
        record_mapping(self.mapping)
        return S3RestoreInventory(1, 0)

    def test_claim_mapping_and_verified_receipt_are_ordered_and_encrypted(self):
        with patch("foodtech_business_api.s3_recovery_journal.replay_s3_recovery", side_effect=self.run_one), \
                Stubber(self.client) as stub:
            stub.add_response("put_item", {})
            stub.add_response("transact_write_items", {})
            stub.add_response("update_item", {})
            self.assertEqual(self.replay(), S3RestoreInventory(1, 0))
            stub.assert_no_pending_responses()
        claim = self.calls["PutItem"][0]
        self.assertEqual(claim["ConditionExpression"], "attribute_not_exists(pk)")
        self.assertEqual(claim["Item"]["state"], {"S": "IN_PROGRESS"})
        advance, put = self.calls["TransactWriteItems"][0]["TransactItems"]
        self.assertEqual(put["Put"]["Item"]["encrypted_mapping"], {"B": b"encrypted-mapping"})
        self.assertNotIn("account/private", repr(self.calls))
        self.assertNotIn("destination-version", repr(self.calls))
        self.assertIn("next_index = :index", advance["Update"]["ConditionExpression"])
        self.assertEqual(self.sdk.encrypt.call_args.kwargs["encryption_context"]["attempt_id"], self.attempt)
        self.assertIn("destination-version", self.sdk.encrypt.call_args.kwargs["source"].decode("ascii"))
        receipt = self.calls["UpdateItem"][0]
        self.assertEqual(receipt["ExpressionAttributeValues"][":index"], {"N": "1"})
        self.assertEqual(receipt["ExpressionAttributeValues"][":verified"], {"S": "VERIFIED"})

    def test_overlapping_prefixes_cannot_claim_the_same_bucket(self):
        def claim_only(_s3, *, plan, claim_destination, **_):
            claim_destination(plan)
            raise RuntimeError("synthetic interrupted replay")

        with patch("foodtech_business_api.s3_recovery_journal.replay_s3_recovery", side_effect=claim_only), \
                Stubber(self.client) as stub:
            stub.add_response("put_item", {})
            stub.add_client_error("put_item", service_error_code="ConditionalCheckFailedException")
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.replay()
            with self.assertRaisesRegex(S3RecoveryJournalConflict, "already reserved"):
                self.replay(replace(self.plan, prefix="account/sub/"), attempt=str(uuid4()))
            stub.assert_no_pending_responses()
        first, second = self.calls["PutItem"]
        self.assertEqual(first["Item"]["pk"], second["Item"]["pk"])
        self.assertEqual(self.calls["UpdateItem"], [])
        self.sdk.encrypt.assert_not_called()

    def test_failed_mapping_transaction_does_not_record_verified(self):
        with patch("foodtech_business_api.s3_recovery_journal.replay_s3_recovery", side_effect=self.run_one), \
                Stubber(self.client) as stub:
            stub.add_response("put_item", {})
            stub.add_client_error("transact_write_items", service_error_code="TransactionCanceledException")
            with self.assertRaisesRegex(S3RecoveryJournalConflict, "could not be recorded"):
                self.replay()
            stub.assert_no_pending_responses()
        self.assertEqual(self.calls["UpdateItem"], [])


class VerifiedS3RecoveryJournalTests(unittest.TestCase):
    def setUp(self):
        S3RecoveryJournalTests.setUp(self)
        self.verifier_plan = replace(self.plan, steps=self.plan.steps + (
            S3RecoveryStep(self.mapping.key, "source-marker", True),))
        self.fingerprint = s3_recovery_plan_digest(self.verifier_plan, self.destination_key)
        self.head = self.journal._head_key(self.plan.restored_bucket)
        self.head_item = self.encode({**self.head, "attempt_id": self.attempt, "plan_digest": self.fingerprint,
            "state": "VERIFIED", "next_index": 2, "step_count": 2, "object_versions": 1, "delete_markers": 1})

    @staticmethod
    def encode(values):
        return {key: TypeSerializer().serialize(value) for key, value in values.items()}

    def stub_head(self, stub, item=None):
        stub.add_response("get_item", {"Item": item if item is not None else self.head_item},
            {"TableName": self.table, "Key": self.encode(self.head), "ConsistentRead": True})

    def step(self, index):
        return self.encode({"pk": self.head["pk"], "sk": f"STEP#{index:016d}",
                            "encrypted_mapping": f"cipher-{index}".encode()})

    def page(self, stub, rows, *, cursor=None, after=None, limit=3):
        params = {"TableName": self.table, "ConsistentRead": True, "Limit": limit,
                  "KeyConditionExpression": "pk = :bucket AND begins_with(sk, :step)",
                  "ExpressionAttributeValues": self.encode({":bucket": self.head["pk"], ":step": "STEP#"})}
        if after is not None:
            params["ExclusiveStartKey"] = after
        page = {"Items": rows, "Count": len(rows)}
        if cursor is not None:
            page["LastEvaluatedKey"] = cursor
        stub.add_response("query", page, params)

    def configure_decrypt(self, *, wrong_field=None, duplicate_destination=False, wrong_source=False):
        def decrypt(*, source, keyring, encryption_context):
            self.assertIs(keyring, self.journal.keyring)
            index = int(source.decode().removeprefix("cipher-"))
            expected = {"purpose": "S3_RECOVERY_MAPPING", "attempt_id": self.attempt, "plan_digest": self.fingerprint,
                        "index": str(index), "journal": self.table}
            self.assertEqual(encryption_context, expected)
            actual = dict(expected, **{"aws-crypto-public-key": "synthetic-header-value"})
            if wrong_field is not None:
                actual[wrong_field] = "different"
            step = self.verifier_plan.steps[index]
            data = [step.key, "wrong-source" if wrong_source else step.source_version_id,
                    self.mapping.restored_version_id if index == 0 or duplicate_destination else "marker-copy"]
            return json.dumps(data, separators=(",", ":")).encode(), SimpleNamespace(
                algorithm=SUITE, encryption_context=actual)
        self.sdk.decrypt.side_effect = decrypt

    def read(self, **overrides):
        options = dict(attempt_id=self.attempt, plan=self.verifier_plan, expected_digest=self.fingerprint,
                       restored_kms_key=self.destination_key, max_steps=10)
        return self.journal.read_verified(**{**options, **overrides})

    def test_reads_exact_completed_mapping_across_pages(self):
        self.configure_decrypt()
        a, b = self.step(0), self.step(1)
        first_cursor = {key: a[key] for key in ("pk", "sk")}
        last_cursor = {key: b[key] for key in ("pk", "sk")}
        with Stubber(self.client) as stub:
            self.stub_head(stub)
            self.page(stub, [a], cursor=first_cursor)
            self.page(stub, [b], cursor=last_cursor, after=first_cursor, limit=2)
            self.page(stub, [], after=last_cursor, limit=1)
            self.stub_head(stub)
            self.assertEqual(self.read(), (self.mapping, S3RecoveryVersionMapping(
                self.mapping.key, "source-marker", "marker-copy")))
            stub.assert_no_pending_responses()

    def test_mismatched_head_does_not_read_or_decrypt_steps(self):
        for changed in ({"state": {"S": "IN_PROGRESS"}}, {"next_index": {"N": "1"}},
                        {"object_versions": {"N": "2"}}, {"attempt_id": {"S": str(uuid4())}}):
            with self.subTest(changed=changed), Stubber(self.client) as stub:
                self.stub_head(stub, {**self.head_item, **changed})
                with self.assertRaisesRegex(S3RecoveryJournalConflict, "completed"):
                    self.read()
                stub.assert_no_pending_responses()
        self.sdk.decrypt.assert_not_called()

    def test_truncated_reordered_or_extra_steps_fail_closed(self):
        a, b = self.step(0), self.step(1)
        for rows in ([a], [b, a], [a, b, self.step(2)]):
            with self.subTest(length=len(rows)), Stubber(self.client) as stub:
                self.configure_decrypt()
                self.stub_head(stub)
                self.page(stub, rows)
                with self.assertRaises(S3RecoveryJournalConflict):
                    self.read()
                stub.assert_no_pending_responses()

    def test_wrong_mapping_context_order_or_duplicate_target_rejected(self):
        for edits in ({"wrong_field": "attempt_id"}, {"wrong_field": "plan_digest"},
                      {"wrong_field": "index"}, {"wrong_field": "journal"},
                      {"wrong_source": True}, {"duplicate_destination": True}):
            with self.subTest(edits=edits), Stubber(self.client) as stub:
                self.configure_decrypt(**edits)
                self.stub_head(stub)
                self.page(stub, [self.step(0), self.step(1)])
                with self.assertRaises(S3RecoveryJournalConflict):
                    self.read()
                stub.assert_no_pending_responses()

    def test_head_change_after_completing_steps_prevents_result(self):
        self.configure_decrypt()
        with Stubber(self.client) as stub:
            self.stub_head(stub)
            self.page(stub, [self.step(0), self.step(1)])
            self.stub_head(stub, {**self.head_item, "state": {"S": "EXPIRED"}})
            with self.assertRaisesRegex(S3RecoveryJournalConflict, "completed"):
                self.read()
            stub.assert_no_pending_responses()

    def test_writer_and_reader_share_real_authenticated_envelope(self):
        from aws_cryptographic_material_providers.mpl import AwsCryptographicMaterialProviders
        from aws_cryptographic_material_providers.mpl.config import MaterialProvidersConfig
        from aws_cryptographic_material_providers.mpl.models import AesWrappingAlg, CreateRawAesKeyringInput
        providers = AwsCryptographicMaterialProviders(config=MaterialProvidersConfig())
        keyring = providers.create_raw_aes_keyring(input=CreateRawAesKeyringInput(
            key_namespace="foodtech-test", key_name="local-only", wrapping_key=bytes(range(32)),
            wrapping_alg=AesWrappingAlg.ALG_AES256_GCM_IV12_TAG16))
        self.journal = S3RecoveryJournal(client=self.client, table_arn=self.table, key_arn=self.key,
            kms_client=object(), providers=Mock(create_aws_kms_keyring=Mock(return_value=keyring)))
        mappings = (self.mapping, S3RecoveryVersionMapping(self.mapping.key, "source-marker", "marker-copy"))

        def replay(_client, *, plan, restored_kms_key, claim_destination, record_mapping):
            claim_destination(plan)
            for mapping in mappings:
                record_mapping(mapping)
            return S3RestoreInventory(1, 1)

        with patch("foodtech_business_api.s3_recovery_journal.replay_s3_recovery", side_effect=replay), \
                Stubber(self.client) as stub:
            stub.add_response("put_item", {})
            for _ in mappings:
                stub.add_response("transact_write_items", {})
            stub.add_response("update_item", {})
            self.journal.replay(object(), attempt_id=self.attempt, plan=self.verifier_plan,
                                restored_kms_key=self.destination_key)
            stub.assert_no_pending_responses()
        records = [call["TransactItems"][1]["Put"]["Item"] for call in self.calls["TransactWriteItems"]]
        with Stubber(self.client) as stub:
            self.stub_head(stub)
            self.page(stub, records)
            self.stub_head(stub)
            self.assertEqual(self.read(), mappings)
            stub.assert_no_pending_responses()
        # A genuine envelope from an adjacent step cannot be substituted.
        swapped = {**records[0], "encrypted_mapping": records[1]["encrypted_mapping"]}
        with Stubber(self.client) as stub:
            self.stub_head(stub)
            self.page(stub, [swapped, records[1]])
            with self.assertLogs("aws_encryption_sdk", level="ERROR"), \
                    self.assertRaisesRegex(S3RecoveryJournalConflict, "authenticated"):
                self.read()
            stub.assert_no_pending_responses()

    def test_zero_step_requires_complete_empty_query_and_stable_verified_head(self):
        plan = replace(self.verifier_plan, steps=())
        digest = s3_recovery_plan_digest(plan, self.destination_key)
        head = self.encode({**self.head, "attempt_id": self.attempt, "plan_digest": digest,
            "state": "VERIFIED", "next_index": 0, "step_count": 0, "object_versions": 0, "delete_markers": 0})
        with Stubber(self.client) as stub:
            self.stub_head(stub, head)
            self.page(stub, [], limit=1)
            self.stub_head(stub, head)
            self.assertEqual(self.read(plan=plan, expected_digest=digest), ())
            stub.assert_no_pending_responses()
        self.sdk.decrypt.assert_not_called()

    def test_invalid_scope_and_unreviewed_digest_have_no_aws_calls(self):
        with Stubber(self.client) as stub:
            for cap in (0, True, 1, 10001):
                with self.subTest(cap=cap), self.assertRaises(ValueError):
                    self.read(max_steps=cap)
            with self.assertRaisesRegex(S3RecoveryJournalConflict, "digest"):
                self.read(expected_digest="0" * 64)
            stub.assert_no_pending_responses()
        self.sdk.decrypt.assert_not_called()
