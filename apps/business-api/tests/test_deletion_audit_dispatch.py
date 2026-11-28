import base64
import hashlib
import io
import unittest
from dataclasses import asdict, replace
from unittest.mock import create_autospec
from uuid import uuid4

import boto3
from botocore.exceptions import ClientError
from botocore.response import StreamingBody
from botocore.stub import Stubber

from foodtech_business_api.deletion_audit_chain import (
    AuditChainHead, DeletionAuditChain, DeletionAuditEvidence, _record,
)
from foodtech_business_api.deletion_audit_dispatch import (
    AuditDispatchConflict, AuditDispatchRetry, DeletionAuditDispatcher, _attributes, audit_evidence_fingerprint,
)


class DeletionAuditDispatchTest(unittest.TestCase):
    def setUp(self):
        self.owner = "123456789012"
        self.ddb = boto3.client("dynamodb", region_name="ap-southeast-2", aws_access_key_id="synthetic",
                                aws_secret_access_key="synthetic")
        self.stub = Stubber(self.ddb)
        self.stub.activate()
        self.addCleanup(self.stub.deactivate)
        self.chain = create_autospec(DeletionAuditChain, instance=True)
        self.chain.scope = {"ExpectedBucketOwner": self.owner}
        self.dispatch = DeletionAuditDispatcher(self.ddb, self.chain, owner=self.owner)
        self.evidence = DeletionAuditEvidence(str(uuid4()), "a" * 64, "2026-11-25T00:00:00Z", "2026-11-29T00:00:00Z",
                                              "WITHDRAWAL_WORKER", "withdrawal-7d-v1")
        self.head = AuditChainHead(1, "b" * 64)
        self.partition = "EVENT_AUDIT#DELETION#V1"
        self.event_key = "EVENT#" + self.evidence.deletion_receipt
        self.table = f"arn:aws:dynamodb:ap-southeast-2:{self.owner}:table/foodtech-audit-dispatch-dev"
        self.transactions = []
        self.ddb.meta.events.register(
            "before-parameter-build.dynamodb.TransactWriteItems",
            lambda params, **_: self.transactions.append(params["TransactItems"]),
        )

    def read(self, key, item=None):
        identity = {"pk": self.partition, "sk": key}
        self.stub.add_response("get_item", {} if item is None else {"Item": _attributes({**identity, **item})},
                               {"TableName": self.table, "Key": _attributes(identity), "ConsistentRead": True})

    def event(self, phase, digest=None):
        content = ({"evidence": asdict(self.evidence)} if phase == "PENDING"
                   else {"fingerprint": audit_evidence_fingerprint(self.evidence)})
        self.read(self.event_key, {**content, "phase": phase, "sequence": 1, "digest": digest})

    def cursor_pending(self):
        self.read("HEAD", {"sequence": 0, "digest": None, "pending": self.evidence.deletion_receipt})

    def confirm(self):
        self.stub.assert_no_pending_responses()
        for transaction in self.transactions:
            self.assertEqual(len(transaction), 2)
            for action in transaction:
                payload, = action.values()
                self.assertEqual(payload["TableName"], self.table)
                self.assertEqual(payload["ReturnValuesOnConditionCheckFailure"], "NONE")

    def test_reserves_before_append_and_commits_cursor_and_receipt_together(self):
        self.read(self.event_key)
        self.read("HEAD")
        self.stub.add_response("transact_write_items", {})
        self.stub.add_response("transact_write_items", {})
        self.chain.append.return_value = self.head
        self.assertEqual(self.dispatch.publish_completed(self.evidence), self.head)
        self.chain.append.assert_called_once_with(previous=None, evidence=self.evidence)
        reserve, commit = self.transactions
        self.assertIn("attribute_not_exists(#pending)", reserve[0]["Update"]["ConditionExpression"])
        self.assertEqual(reserve[1]["Put"]["Item"]["phase"], {"S": "PENDING"})
        self.assertEqual(reserve[1]["Put"]["Item"]["sequence"], {"N": "1"})
        self.assertIn("REMOVE #pending", commit[0]["Update"]["UpdateExpression"])
        receipt_update = commit[1]["Update"]
        self.assertEqual(receipt_update["ExpressionAttributeValues"][":published"], {"S": "PUBLISHED"})
        self.assertIn("REMOVE #evidence", receipt_update["UpdateExpression"])
        self.assertEqual(receipt_update["ExpressionAttributeValues"][":fingerprint"], {"S": audit_evidence_fingerprint(self.evidence)})
        self.confirm()

    def test_resume_after_s3_committed_but_cursor_update_was_interrupted(self):
        body = _record(1, None, self.evidence)
        digest = hashlib.sha256(body)
        key = f"arn:aws:kms:ap-southeast-2:{self.owner}:key/22222222-2222-2222-2222-222222222222"
        s3 = boto3.client("s3", region_name="ap-southeast-2", aws_access_key_id="synthetic",
                          aws_secret_access_key="synthetic")
        object_args = {"Bucket": f"foodtech-event-audit-{self.owner}-dev", "ExpectedBucketOwner": self.owner,
                       "Key": "deletion/v1/0000000000000001.json"}
        put_args = {**object_args, "Body": body, "IfNoneMatch": "*", "ContentType": "application/json",
                    "ChecksumAlgorithm": "SHA256", "ChecksumSHA256": base64.b64encode(digest.digest()).decode(),
                    "ServerSideEncryption": "aws:kms", "SSEKMSKeyId": key, "BucketKeyEnabled": False}
        ack = {"VersionId": "original-version", "ServerSideEncryption": "aws:kms", "SSEKMSKeyId": key}
        self.read(self.event_key)
        self.read("HEAD")
        self.stub.add_response("transact_write_items", {})
        self.stub.add_client_error("transact_write_items", service_error_code="InternalServerError",
                                   http_status_code=500)
        self.cursor_pending()
        self.event("PENDING")
        self.stub.add_response("transact_write_items", {})
        with Stubber(s3) as storage:
            storage.add_response("put_object", ack, put_args)
            storage.add_client_error("put_object", service_error_code="PreconditionFailed", http_status_code=412,
                                     expected_params=put_args)
            storage.add_response("get_object", {
                **ack, "ContentLength": len(body), "Body": StreamingBody(io.BytesIO(body), len(body)),
            }, object_args)
            first = DeletionAuditDispatcher(self.ddb, DeletionAuditChain(s3, owner=self.owner, storage_key_arn=key),
                                            owner=self.owner)
            with self.assertRaises(ClientError):
                first.publish_completed(self.evidence)
            restarted = DeletionAuditDispatcher(self.ddb, DeletionAuditChain(s3, owner=self.owner, storage_key_arn=key),
                                                owner=self.owner)
            self.assertEqual(restarted.resume_pending(), AuditChainHead(1, digest.hexdigest()))
            storage.assert_no_pending_responses()
        self.confirm()

    def test_busy_cursor_refuses_a_different_event_without_appending(self):
        other = replace(self.evidence, event_id=str(uuid4()), deletion_receipt="c" * 64)
        self.read("EVENT#" + other.deletion_receipt)
        self.cursor_pending()
        with self.assertRaises(AuditDispatchRetry):
            self.dispatch.publish_completed(other)
        self.chain.append.assert_not_called()
        self.confirm()

    def test_published_retry_does_not_append_again_and_invalid_retry_fails(self):
        self.event("PUBLISHED", digest=self.head.digest)
        self.assertEqual(self.dispatch.publish_completed(self.evidence), self.head)
        self.event("PUBLISHED", digest=self.head.digest)
        with self.assertRaises(AuditDispatchConflict):
            self.dispatch.publish_completed(replace(self.evidence, event_id=str(uuid4())))
        self.chain.append.assert_not_called()
        self.confirm()

    def test_concurrent_success_confirms_the_same_durable_receipt(self):
        self.cursor_pending()
        self.event("PENDING")
        self.stub.add_client_error(
            "transact_write_items", service_error_code="TransactionCanceledException", http_status_code=400,
            modeled_fields={"CancellationReasons": [{"Code": "ConditionalCheckFailed"}, {"Code": "None"}]},
        )
        self.event("PUBLISHED", digest=self.head.digest)
        self.chain.append.return_value = self.head
        self.assertEqual(self.dispatch.resume_pending(), self.head)
        self.confirm()

    def test_failed_append_does_not_advance_cursor(self):
        self.cursor_pending()
        self.event("PENDING")
        self.chain.append.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.dispatch.resume_pending()
        self.assertEqual(self.transactions, [])
        self.confirm()
