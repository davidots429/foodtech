import base64
import hashlib
import io
import unittest
from dataclasses import replace
from uuid import uuid4

import boto3
from botocore.exceptions import ClientError
from botocore.response import StreamingBody
from botocore.stub import Stubber

from foodtech_business_api.deletion_audit_chain import (
    AuditChainError,
    AuditChainHead,
    DeletionAuditChain,
    DeletionAuditEvidence,
    KmsDeletionAuditReceipt,
    _record,
    deletion_audit_receipt,
)


class DeletionAuditChainTest(unittest.TestCase):
    def setUp(self):
        self.owner = "123456789012"
        self.key = f"arn:aws:kms:ap-southeast-2:{self.owner}:key/22222222-2222-2222-2222-222222222222"
        self.client = boto3.client("s3", region_name="ap-southeast-2", aws_access_key_id="synthetic",
                                   aws_secret_access_key="synthetic")
        self.stub = Stubber(self.client)
        self.addCleanup(self.stub.deactivate)
        self.stub.activate()
        self.chain = DeletionAuditChain(self.client, owner=self.owner, storage_key_arn=self.key)
        self.request = str(uuid4())
        self.first = DeletionAuditEvidence(
            str(uuid4()), deletion_audit_receipt(self.request, receipt_key=b"a" * 32),
            "2026-11-25T00:00:00Z", "2026-11-29T09:00:00+00:00", "WITHDRAWAL_WORKER", "withdrawal-7d-v1",
        )
        self.second = replace(self.first, event_id=str(uuid4()),
                              deletion_receipt=deletion_audit_receipt(str(uuid4()), receipt_key=b"a" * 32))
        self.first_bytes = _record(1, None, self.first)
        self.first_head = AuditChainHead(1, hashlib.sha256(self.first_bytes).hexdigest())
        self.second_bytes = _record(2, self.first_head.digest, self.second)
        self.second_head = AuditChainHead(2, hashlib.sha256(self.second_bytes).hexdigest())

    def object_args(self, sequence):
        return {"Bucket": f"foodtech-event-audit-{self.owner}-dev", "ExpectedBucketOwner": self.owner,
                "Key": f"deletion/v1/{sequence:016d}.json"}

    def put(self, sequence, body, *, code=None, status=412):
        expected = {
            **self.object_args(sequence), "Body": body, "IfNoneMatch": "*", "ContentType": "application/json",
            "ChecksumAlgorithm": "SHA256", "ChecksumSHA256": base64.b64encode(hashlib.sha256(body).digest()).decode(),
            "ServerSideEncryption": "aws:kms", "SSEKMSKeyId": self.key, "BucketKeyEnabled": False,
        }
        if code:
            self.stub.add_client_error("put_object", service_error_code=code, http_status_code=status,
                                       expected_params=expected)
        else:
            self.stub.add_response("put_object", {
                "VersionId": f"version-{sequence}", "ServerSideEncryption": "aws:kms", "SSEKMSKeyId": self.key,
            }, expected)

    def get(self, sequence, body, **overrides):
        stream = io.BytesIO(body)
        self.stub.add_response("get_object", {
            "Body": StreamingBody(stream, len(body)), "ContentLength": len(body), "VersionId": f"version-{sequence}",
            "ServerSideEncryption": "aws:kms", "SSEKMSKeyId": self.key, **overrides,
        }, self.object_args(sequence))
        return stream

    def test_append_and_verify_two_objects_with_minimal_metadata(self):
        self.put(1, self.first_bytes)
        self.assertEqual(self.chain.append(previous=None, evidence=self.first), self.first_head)
        previous_stream = self.get(1, self.first_bytes)
        self.put(2, self.second_bytes)
        self.assertEqual(self.chain.append(previous=self.first_head, evidence=self.second), self.second_head)
        self.assertTrue(previous_stream.closed)
        self.get(1, self.first_bytes)
        self.get(2, self.second_bytes)
        self.assertEqual(self.chain.verify(self.second_head), 2)
        self.assertNotIn(self.request.encode(), self.first_bytes)
        self.assertNotIn(b"capsule_locator", self.first_bytes)
        self.assertIn(b'"completed_at":"2026-11-29T09:00:00.000000Z"', self.first_bytes)
        self.stub.assert_no_pending_responses()

    def test_exact_retry_and_different_body_conflict(self):
        for other in (self.first_bytes, _record(1, None, self.second)):
            self.put(1, self.first_bytes, code="PreconditionFailed")
            self.get(1, other)
            if other == self.first_bytes:
                self.assertEqual(self.chain.append(previous=None, evidence=self.first), self.first_head)
            else:
                with self.assertRaisesRegex(AuditChainError, "different evidence"):
                    self.chain.append(previous=None, evidence=self.first)
        self.stub.assert_no_pending_responses()

    def test_uncertain_conditional_conflict_propagates_without_bypassing_the_condition(self):
        self.put(1, self.first_bytes, code="ConditionalRequestConflict", status=409)
        with self.assertRaises(ClientError):
            self.chain.append(previous=None, evidence=self.first)
        self.stub.assert_no_pending_responses()

    def test_reject_bad_predecessor_and_repeated_last_evidence_before_put(self):
        self.get(1, self.first_bytes)
        with self.assertRaisesRegex(AuditChainError, "trusted digest"):
            self.chain.append(previous=AuditChainHead(1, "a" * 64), evidence=self.second)
        self.get(1, self.first_bytes)
        with self.assertRaisesRegex(AuditChainError, "already records"):
            self.chain.append(previous=self.first_head, evidence=self.first)
        self.stub.assert_no_pending_responses()

    def test_verify_retained_range_with_trusted_anchor(self):
        self.get(2, self.second_bytes)
        self.assertEqual(self.chain.verify(self.second_head, after=self.first_head), 1)
        self.stub.assert_no_pending_responses()

    def test_verify_rejects_wrong_predecessor_tail_and_duplicate_receipt(self):
        for content, message in (
            (_record(2, "a" * 64, self.second), "broken link"),
            (_record(2, self.first_head.digest, replace(self.second, deletion_receipt=self.first.deletion_receipt)),
             "repeated evidence"),
            (self.second_bytes, "trusted digest"),
        ):
            self.get(1, self.first_bytes)
            self.get(2, content)
            with self.assertRaisesRegex(AuditChainError, message):
                self.chain.verify(AuditChainHead(2, "b" * 64))
        self.stub.assert_no_pending_responses()

    def test_verify_rejects_missing_record_and_noncanonical_data(self):
        self.stub.add_client_error("get_object", service_error_code="NoSuchKey", http_status_code=404,
                                   expected_params=self.object_args(1))
        with self.assertRaises(ClientError):
            self.chain.verify(self.first_head)
        self.get(1, self.first_bytes + b"\n")
        with self.assertRaisesRegex(AuditChainError, "invalid stored audit"):
            self.chain.verify(self.first_head)
        self.stub.assert_no_pending_responses()

    def test_storage_must_be_versioned_and_encrypted_with_the_reviewed_key(self):
        for overrides in ({"VersionId": "null"}, {"SSEKMSKeyId": "unexpected"}, {"BucketKeyEnabled": True}):
            stream = self.get(1, self.first_bytes, **overrides)
            with self.assertRaisesRegex(AuditChainError, "acknowledgement"):
                self.chain.verify(self.first_head)
            self.assertTrue(stream.closed)
        self.stub.assert_no_pending_responses()

    def test_reject_invalid_inputs(self):
        for changes in ({"requested_at": "2026-11-25T00:00:00"}, {"completed_at": "2026-11-24T00:00:00Z"},
                        {"actor_role": "some-user"}, {"deletion_receipt": self.request}):
            with self.assertRaises(ValueError):
                replace(self.first, **changes)
        self.assertNotEqual(self.first.deletion_receipt, deletion_audit_receipt(self.request, receipt_key=b"b" * 32))
        with self.assertRaises(ValueError):
            deletion_audit_receipt(self.request, receipt_key=b"short")


class KmsDeletionAuditReceiptTests(unittest.TestCase):
    def setUp(self):
        self.account = "123456789012"
        self.key = f"arn:aws:kms:ap-southeast-2:{self.account}:key/11111111-1111-4111-8111-111111111111"
        self.request = str(uuid4())
        self.client = boto3.client("kms", region_name="ap-southeast-2", aws_access_key_id="synthetic",
                                   aws_secret_access_key="synthetic")
        self.signer = KmsDeletionAuditReceipt(self.client, account=self.account, key_arn=self.key)
        self.args = {"KeyId": self.key, "MacAlgorithm": "HMAC_SHA_256",
                     "Message": b"foodtech:deletion-audit:v1\x00" + self.request.encode("ascii")}

    def test_fixed_key_preserves_existing_receipt_and_request_domain(self):
        expected = deletion_audit_receipt(self.request, receipt_key=b"k" * 32)
        with Stubber(self.client) as stub:
            stub.add_response("generate_mac", {"KeyId": self.key, "MacAlgorithm": "HMAC_SHA_256",
                                              "Mac": bytes.fromhex(expected)}, self.args)
            self.assertEqual(self.signer(self.request), expected)
            stub.assert_no_pending_responses()

    def test_mismatched_key_algorithm_or_mac_length_cannot_issue_receipt(self):
        base = {"KeyId": self.key, "MacAlgorithm": "HMAC_SHA_256", "Mac": b"x" * 32}
        with Stubber(self.client) as stub:
            for change in ({"KeyId": self.key.replace(self.account, "000000000000")},
                           {"MacAlgorithm": "HMAC_SHA_384"}, {"Mac": b"x" * 31}):
                stub.add_response("generate_mac", base | change, self.args)
                with self.assertRaisesRegex(ValueError, "invalid deletion audit receipt response"):
                    self.signer(self.request)
            with self.assertRaises(ValueError):
                self.signer("invalid-request")
            stub.assert_no_pending_responses()
        with self.assertRaises(ValueError):
            KmsDeletionAuditReceipt(self.client, account=self.account, key_arn="alias/audit")
