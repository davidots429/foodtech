import unittest
from dataclasses import replace
from datetime import datetime
from uuid import uuid4

import boto3
from botocore.exceptions import ClientError
from botocore.stub import Stubber

from foodtech_business_api.deletion_audit_chain import DeletionAuditEvidence, deletion_audit_receipt
from foodtech_business_api.deletion_audit_dispatch import audit_evidence_fingerprint
from foodtech_business_api.deletion_completion import (
    CompletionPlan, DeletionCompletionConflict, DeletionCompletionProofStore, DeletionCompletionStore,
)


class DeletionCompletionTests(unittest.TestCase):
    def setUp(self):
        self.client = boto3.client("dynamodb", region_name="ap-southeast-2", aws_access_key_id="synthetic",
                                   aws_secret_access_key="synthetic")
        self.calls = []
        self.client.meta.events.register("before-parameter-build.dynamodb.TransactWriteItems",
                                         lambda params, **_: self.calls.append(params["TransactItems"]))
        request_id = str(uuid4())
        def derive_receipt(value):
            return deletion_audit_receipt(value, receipt_key=b"synthetic-receipt-key-for-tests-only")
        evidence = DeletionAuditEvidence(str(uuid4()), derive_receipt(request_id), "2026-11-22T00:00:00Z",
                                         "2026-11-29T00:00:00Z", "WITHDRAWAL_WORKER", "withdrawal-7d-v1")
        completed = int(datetime.fromisoformat(evidence.completed_at).timestamp())
        self.now = completed + 1
        self.plan = CompletionPlan(request_id, 4, "2026-11-22T00:00:00+00:00", "b" * 64, "d" * 64,
                                   completed + 604800, completed + 604900, completed + 605000, evidence)
        self.store = DeletionCompletionStore(self.client, account="123456789012", clock=lambda: self.now)
        self.proofs = DeletionCompletionProofStore(self.client, account="123456789012", clock=lambda: self.now,
            derive_receipt=derive_receipt)

    def failed_condition(self, stub):
        stub.add_client_error("transact_write_items", service_error_code="TransactionCanceledException",
                              http_status_code=400, modeled_fields={"CancellationReasons": [
                                  {"Code": "ConditionalCheckFailed"}, {"Code": "None"}, {"Code": "None"}, {"Code": "None"},
                              ]})

    def test_atomic_proof_check_registry_completion_and_minimal_outbox(self):
        with Stubber(self.client) as stub:
            stub.add_response("transact_write_items", {})
            self.assertTrue(self.store.finalize(self.plan))
            stub.assert_no_pending_responses()
        proof, identity, registry, outbox = self.calls[0]
        proof = proof["ConditionCheck"]
        self.assertEqual(proof["Key"], {"pk": {"S": "COMPLETION_PROOF#" + self.plan.request_id},
                                         "sk": {"S": "VERIFIED"}})
        self.assertEqual(proof["ExpressionAttributeValues"][":scope"], {"S": "COMPLETE_ACCOUNT"})
        self.assertEqual(proof["ExpressionAttributeValues"][":completed_at"], {"S": self.plan.audit.completed_at})
        self.assertIn("registry_version = :version", proof["ConditionExpression"])
        self.assertIn("proof_digest = :digest", proof["ConditionExpression"])
        self.assertEqual(proof["ExpressionAttributeValues"][":receipt"], {"S": self.plan.audit.deletion_receipt})
        self.assertIn("audit_event_id = :event", proof["ConditionExpression"])
        receipt = identity["ConditionCheck"]
        self.assertEqual(receipt["Key"], {"pk": {"S": "IDENTITY_PURGE#" + self.plan.request_id},
                                         "sk": {"S": "VERIFIED"}})
        self.assertEqual(receipt["ExpressionAttributeValues"][":purged"], {"S": "PURGED"})
        self.assertEqual(receipt["ExpressionAttributeValues"][":operational"],
                         proof["ExpressionAttributeValues"][":operational"])
        update = registry["Update"]
        self.assertIn("#status = :deleting AND #version = :expected", update["ConditionExpression"])
        self.assertIn("attribute_not_exists(reconciliation_hold_until)", update["ConditionExpression"])
        self.assertEqual(update["ExpressionAttributeValues"][":next"], {"N": "5"})
        item = outbox["Put"]["Item"]
        self.assertEqual(item["pk"], {"S": "OUTBOX#DELETION_AUDIT"})
        self.assertNotIn(self.plan.request_id, repr(item))
        self.assertNotIn("capsule_locator", repr(item))
        self.assertEqual({next(iter(action.values()))["ReturnValuesOnConditionCheckFailure"]
                          for action in self.calls[0]}, {"NONE"})

    def test_missing_proof_or_stale_version_without_exact_match_is_rejected(self):
        with Stubber(self.client) as stub:
            self.failed_condition(stub)
            stub.add_response("transact_get_items", {"Responses": [{}, {}]})
            with self.assertRaises(DeletionCompletionConflict):
                self.store.finalize(self.plan)
            stub.assert_no_pending_responses()

    def test_lost_response_is_idempotent_only_for_exact_outbox_and_tombstone(self):
        completed = {**self.store._registry_key(self.plan), **self.store._encode(self.store._completed(self.plan))}
        receipt = {**self.store._outbox_key(self.plan), **self.store._receipt(self.plan)}
        with Stubber(self.client) as stub:
            self.failed_condition(stub)
            stub.add_response("transact_get_items", {"Responses": [{"Item": completed}, {"Item": receipt}]})
            self.assertFalse(self.store.finalize(self.plan))
            self.failed_condition(stub)
            stub.add_response("transact_get_items", {"Responses": [
                {"Item": completed}, {"Item": {**receipt, "state": {"S": "OTHER"}}},
            ]})
            with self.assertRaises(DeletionCompletionConflict):
                self.store.finalize(self.plan)
            stub.assert_no_pending_responses()

    def test_retry_still_matches_after_audit_delivery_removes_the_pending_body(self):
        completed = {**self.store._registry_key(self.plan), **self.store._encode(self.store._completed(self.plan))}
        published = {**self.store._outbox_key(self.plan), **self.store._encode({
            "state": "PUBLISHED", "fingerprint": audit_evidence_fingerprint(self.plan.audit),
            "sequence": 1, "digest": "c" * 64,
        })}
        with Stubber(self.client) as stub:
            self.failed_condition(stub)
            stub.add_response("transact_get_items", {"Responses": [{"Item": completed}, {"Item": published}]})
            self.assertFalse(self.store.finalize(self.plan))
            stub.assert_no_pending_responses()

    def test_operational_failure_is_not_reclassified_as_a_completed_retry(self):
        with Stubber(self.client) as stub:
            stub.add_client_error("transact_write_items", service_error_code="InternalServerError", http_status_code=500)
            with self.assertRaises(ClientError):
                self.store.finalize(self.plan)
            stub.assert_no_pending_responses()

    def test_invalid_request_or_retention_is_rejected_without_writes(self):
        with Stubber(self.client) as stub:
            for changed in ({"request_id": "wrong"}, {"requested_at": "2026-11-23T00:00:00Z"},
                            {"reconcile_until": self.plan.expires_at + 1}, {"expires_at": True}):
                with self.assertRaises(ValueError):
                    replace(self.plan, **changed)
            for time in (self.now - 100, self.plan.reconcile_until):
                self.now = time
                with self.assertRaisesRegex(ValueError, "reviewed retention"):
                    self.store.finalize(self.plan)
            stub.assert_no_pending_responses()

    def record(self, **changes):
        arguments = dict(
            request_id=self.plan.request_id, registry_version=self.plan.registry_version,
            requested_at=self.plan.requested_at, operational_proof_digest=self.plan.operational_proof_digest,
            reconcile_until=self.plan.reconcile_until, expires_at=self.plan.expires_at,
            ttl_delete_after=self.plan.ttl_delete_after, audit=self.plan.audit,
        )
        return self.proofs.record_verified(**(arguments | changes))

    def test_records_join_of_operational_and_identity_attestations_before_completion(self):
        with Stubber(self.client) as stub:
            stub.add_response("transact_write_items", {})
            plan = self.record()
            stub.add_response("transact_write_items", {})
            self.assertTrue(self.store.finalize(plan))
            stub.assert_no_pending_responses()
        recorded, finalized = self.calls
        registry, operational, identity = (action["ConditionCheck"] for action in recorded[:3])
        self.assertIn("attribute_not_exists(reconciliation_hold_until)", registry["ConditionExpression"])
        self.assertEqual(operational["Key"]["pk"], {"S": "OPERATIONAL_PROOF#" + plan.request_id})
        self.assertEqual(operational["ExpressionAttributeValues"][":scope"], {"S": "OPERATIONAL_STORES"})
        self.assertEqual(identity["Key"]["pk"], {"S": "IDENTITY_PURGE#" + plan.request_id})
        self.assertEqual(identity["ExpressionAttributeValues"][":operational"], {"S": plan.operational_proof_digest})
        put = recorded[-1]["Put"]
        self.assertEqual(put["ConditionExpression"], "attribute_not_exists(pk)")
        self.assertNotIn("capsule_locator", put["Item"])
        consumed = finalized[0]["ConditionCheck"]
        for field in ("requested_at", "reconcile_until", "expires_at", "ttl_delete_after"):
            name = "requested" if field == "requested_at" else field
            self.assertIn(f"{field} = :{name}", consumed["ConditionExpression"])
            self.assertEqual(consumed["ExpressionAttributeValues"][f":{name}"], put["Item"][field])
        self.assertEqual(consumed["ExpressionAttributeValues"][":digest"], put["Item"]["proof_digest"])

    def test_verified_join_can_retry_only_the_same_bound_evidence(self):
        with Stubber(self.client) as stub:
            stub.add_response("transact_write_items", {})
            plan = self.record()
            stored = self.calls[0][-1]["Put"]["Item"]
            self.failed_condition(stub)
            stub.add_response("get_item", {"Item": stored}, {
                "TableName": self.proofs.progress, "ConsistentRead": True,
                "Key": {field: stored[field] for field in ("pk", "sk")},
            })
            self.assertEqual(self.record(), plan)
            for response, changes in (({}, {}), ({"Item": stored}, {"expires_at": plan.expires_at + 1})):
                self.failed_condition(stub)
                stub.add_response("get_item", response)
                with self.assertRaises(DeletionCompletionConflict):
                    self.record(**changes)
            stub.assert_no_pending_responses()

    def test_invalid_receipt_stops_before_claiming_another_requests_proof(self):
        with Stubber(self.client) as stub:
            with self.assertRaisesRegex(ValueError, "receipt does not belong"):
                self.record(request_id=str(uuid4()))
            stub.assert_no_pending_responses()
