import unittest
from uuid import uuid4

import boto3
from boto3.dynamodb.types import TypeSerializer
from botocore.stub import Stubber

from foodtech_business_api.deletion_completion import DeletionCompletionConflict
from foodtech_business_api.deletion_operational_proof import DeletionOperationalProofStore, OPERATIONAL_DOMAINS


class OperationalDeletionProofTests(unittest.TestCase):
    def setUp(self):
        self.client = boto3.client("dynamodb", region_name="ap-southeast-2", aws_access_key_id="synthetic",
                                   aws_secret_access_key="synthetic")
        self.store = DeletionOperationalProofStore(self.client, account="123456789012")
        self.scope = {"request_id": str(uuid4()), "registry_version": 4, "policy_version": "withdrawal-7d-v1"}
        self.ser = TypeSerializer()
        self.writes = []
        self.client.meta.events.register("before-parameter-build.dynamodb.TransactWriteItems",
                                         lambda params, **_: self.writes.append(params["TransactItems"]))
        self.rows = []
        for index, domain in enumerate(("WRITER_FENCE", *OPERATIONAL_DOMAINS)):
            key = {"pk": f"DELETION_ATTESTATION#{domain}#{self.scope['request_id']}", "sk": "VERIFIED"}
            fields = {"registry_version": 4, "policy_version": "withdrawal-7d-v1", "verification_digest": f"{index:064x}"}
            if domain == "WRITER_FENCE":
                fields["state"] = "HELD"
            else:
                fields.update(state="VERIFIED", residual_count=0, writer_fence_digest="0" * 64)
            self.rows.append({"Item": {name: self.ser.serialize(value) for name, value in (key | fields).items()}})

    def snapshot(self, stub, rows=None):
        stub.add_response("transact_get_items", {"Responses": self.rows if rows is None else rows}, {
            "TransactItems": [{"Get": {"TableName": self.store.progress, "Key": {
                field: row["Item"][field] for field in ("pk", "sk")
            }}} for row in self.rows],
        })

    def test_materializes_complete_scope_with_a_snapshot_guard_on_every_source(self):
        with Stubber(self.client) as stub:
            self.snapshot(stub)
            stub.add_response("transact_write_items", {})
            digest = self.store.record_verified(**self.scope)
            stub.assert_no_pending_responses()
        actions, = self.writes
        registry, *guards, put = actions
        self.assertIn("attribute_not_exists(reconciliation_hold_until)", registry["ConditionCheck"]["ConditionExpression"])
        self.assertEqual(len(guards), len(self.rows))
        for guard, row in zip(guards, self.rows, strict=True):
            check = guard["ConditionCheck"]
            self.assertEqual(check["Key"], {name: row["Item"][name] for name in ("pk", "sk")})
            for field in check["ExpressionAttributeNames"].values():
                self.assertIn(row["Item"][field], check["ExpressionAttributeValues"].values())
        proof = put["Put"]["Item"]
        self.assertEqual(proof["scope"], {"S": "OPERATIONAL_STORES"})
        self.assertEqual(proof["proof_digest"], {"S": digest})
        self.assertEqual(put["Put"]["ConditionExpression"], "attribute_not_exists(pk)")

    def test_missing_stale_nonzero_or_unfenced_source_cannot_issue_a_proof(self):
        original = self.rows[-1]["Item"]
        changed_fields = {
            "registry_version": {"N": "3"}, "policy_version": {"S": "older"},
            "residual_count": {"N": "1"}, "writer_fence_digest": {"S": "b" * 64},
        }
        cases = [{}] + [{"Item": original | {name: value}} for name, value in changed_fields.items()]
        with Stubber(self.client) as stub:
            for changed in cases:
                self.snapshot(stub, [*self.rows[:-1], changed])
                with self.assertRaises(DeletionCompletionConflict):
                    self.store.record_verified(**self.scope)
            stub.assert_no_pending_responses()
        self.assertEqual(self.writes, [])

    def test_concurrent_change_only_accepts_exact_previously_published_proof(self):
        with Stubber(self.client) as stub:
            self.snapshot(stub)
            stub.add_response("transact_write_items", {})
            digest = self.store.record_verified(**self.scope)
            proof = self.writes[0][-1]["Put"]["Item"]
            for existing in ({"Item": proof}, {"Item": proof | {"proof_digest": {"S": "c" * 64}}}):
                self.snapshot(stub)
                stub.add_client_error("transact_write_items", service_error_code="TransactionCanceledException",
                                      modeled_fields={"CancellationReasons": [{"Code": "ConditionalCheckFailed"}]})
                stub.add_response("get_item", existing)
                if existing["Item"] == proof:
                    self.assertEqual(self.store.record_verified(**self.scope), digest)
                else:
                    with self.assertRaises(DeletionCompletionConflict):
                        self.store.record_verified(**self.scope)
            stub.assert_no_pending_responses()
