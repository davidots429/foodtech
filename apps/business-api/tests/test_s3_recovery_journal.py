import copy
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import boto3
from botocore.stub import Stubber

from foodtech_business_api.deletion_checkpoint_cipher import SUITE
from foodtech_business_api.s3_recovery_journal import S3RecoveryJournal, S3RecoveryJournalConflict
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
