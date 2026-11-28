import unittest
from dataclasses import asdict
from unittest.mock import Mock
from uuid import uuid4

import boto3
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError
from botocore.stub import Stubber

from foodtech_business_api.deletion_audit_chain import AuditChainHead, DeletionAuditEvidence
from foodtech_business_api.deletion_audit_dispatch import audit_evidence_fingerprint
from foodtech_business_api.deletion_audit_outbox import AuditOutboxConflict, DeletionAuditOutbox, audit_outbox_key


class DeletionAuditOutboxTests(unittest.TestCase):
    def setUp(self):
        account = "123456789012"
        self.client = boto3.client("dynamodb", region_name="ap-southeast-2", aws_access_key_id="synthetic",
                                   aws_secret_access_key="synthetic")
        self.publisher = Mock(table=f"arn:aws:dynamodb:ap-southeast-2:{account}:table/foodtech-audit-dispatch-dev")
        self.outbox = DeletionAuditOutbox(self.client, account=account, publisher=self.publisher)
        self.evidence = DeletionAuditEvidence(str(uuid4()), "a" * 64, "2026-11-22T00:00:00Z",
                                              "2026-11-29T00:00:00Z", "WITHDRAWAL_WORKER", "withdrawal-7d-v1")
        self.receipt = self.evidence.deletion_receipt
        self.key = audit_outbox_key(self.receipt)
        self.head = AuditChainHead(1, "b" * 64)
        self.publisher.publish_completed.return_value = self.head
        self.fingerprint = audit_evidence_fingerprint(self.evidence)
        self.pending = {**self.key, "state": {"S": "PENDING"},
                        "evidence": TypeSerializer().serialize(asdict(self.evidence))}
        self.published = {**self.key, "state": {"S": "PUBLISHED"}, "fingerprint": {"S": self.fingerprint},
                          "sequence": {"N": "1"}, "digest": {"S": self.head.digest}}

    def read(self, stub, item):
        stub.add_response("get_item", {} if item is None else {"Item": item}, {
            "TableName": self.outbox.progress, "Key": self.key, "ConsistentRead": True,
        })

    def test_delivery_removes_body_after_publisher_acknowledges(self):
        captured = []
        self.client.meta.events.register("before-parameter-build.dynamodb.UpdateItem",
                                         lambda params, **_: captured.append(params))
        with Stubber(self.client) as stub:
            self.read(stub, self.pending)
            stub.add_response("update_item", {})
            self.assertEqual(self.outbox.deliver(self.receipt), self.head)
            stub.assert_no_pending_responses()
        self.publisher.publish_completed.assert_called_once_with(self.evidence)
        update, = captured
        self.assertEqual(update["TableName"], self.outbox.progress)
        self.assertEqual(update["Key"], self.key)
        self.assertIn("REMOVE #evidence", update["UpdateExpression"])
        self.assertEqual(update["ReturnValuesOnConditionCheckFailure"], "NONE")

    def test_delivered_receipt_returns_without_republishing(self):
        with Stubber(self.client) as stub:
            self.read(stub, self.published)
            self.assertEqual(self.outbox.deliver(self.receipt), self.head)
            stub.assert_no_pending_responses()
        self.publisher.publish_completed.assert_not_called()

    def test_lost_acknowledgement_retries_same_evidence_and_accepts_exact_concurrent_success(self):
        with Stubber(self.client) as stub:
            self.read(stub, self.pending)
            stub.add_client_error("update_item", service_error_code="InternalServerError", http_status_code=500)
            with self.assertRaises(ClientError):
                self.outbox.deliver(self.receipt)
            self.read(stub, self.pending)
            stub.add_client_error("update_item", service_error_code="ConditionalCheckFailedException", http_status_code=400)
            self.read(stub, self.published)
            self.assertEqual(self.outbox.deliver(self.receipt), self.head)
            stub.assert_no_pending_responses()
        self.assertEqual([call.args for call in self.publisher.publish_completed.call_args_list],
                         [(self.evidence,), (self.evidence,)])

    def test_missing_or_unexpected_pending_command_never_reaches_publisher(self):
        with Stubber(self.client) as stub:
            for item in (None, {**self.pending, "request_id": {"S": "unexpected"}}):
                self.read(stub, item)
                with self.assertRaises(AuditOutboxConflict):
                    self.outbox.deliver(self.receipt)
            stub.assert_no_pending_responses()
        self.publisher.publish_completed.assert_not_called()
