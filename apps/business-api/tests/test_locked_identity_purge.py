import unittest
from uuid import uuid4

import boto3
from botocore.stub import Stubber

from foodtech_business_api.locked_identity_purge import IdentityPurgeConflict, LockedIdentityPurge, LockedIdentityPurgePlan


class LockedIdentityPurgeTests(unittest.TestCase):
    def setUp(self):
        self.client = boto3.client("dynamodb", region_name="ap-southeast-2", aws_access_key_id="synthetic",
                                   aws_secret_access_key="synthetic")
        self.store = LockedIdentityPurge(self.client, account="123456789012")
        self.plan = LockedIdentityPurgePlan(
            str(uuid4()), str(uuid4()), str(uuid4()), "A" * 43, 4, 5, 6, 1, "a" * 64,
        )
        self.scopes = self.store._scopes(self.plan)
        self.fields = self.store._conditions(self.plan)
        self.calls = []
        self.client.meta.events.register("before-parameter-build.dynamodb.TransactWriteItems",
                                         lambda params, **_: self.calls.append(params["TransactItems"]))

    def snapshot(self, stub, *, proof=True, emitted=False):
        rows = [{"Item": self.store._encode({**self.scopes[name][1], **fields})}
                if name != "proof" or proof else {} for name, fields in self.fields.items()]
        receipt = self.store._encode({**self.scopes["receipt"][1], **self.store._receipt(self.plan)})
        rows.append({"Item": receipt} if emitted else {})
        stub.add_response("transact_get_items", {"Responses": rows})

    def page(self, stub, names=(), *, limit, truncated=False):
        response = {"Items": [self.store._encode({"pk": self.plan.capsule_locator, "sk": name}) for name in names]}
        if truncated:
            response["LastEvaluatedKey"] = self.store._encode({"pk": self.plan.capsule_locator, "sk": "META"})
        stub.add_response("query", response, {
            "TableName": self.store.capsule, "ConsistentRead": True, "Limit": limit,
            "KeyConditionExpression": "pk = :locator",
            "ExpressionAttributeValues": {":locator": {"S": self.plan.capsule_locator}},
            "ProjectionExpression": "pk, sk",
        })

    def observe_absence(self, stub, residual=False):
        auth = {"pk": f"USER#{self.plan.subject}", "suspended": True, "epoch": self.plan.auth_epoch,
                "deletion_lock_request": self.plan.request_id, "identity_data_purged_request": self.plan.request_id}
        receipt = {**self.scopes["receipt"][1], **self.store._receipt(self.plan)}
        stub.add_response("transact_get_items", {"Responses": [
            {"Item": self.store._encode(auth)}, {}, {}, {"Item": self.store._encode(receipt)},
        ]})
        self.page(stub, ["ENTRY#BILLING#2026-11"] if residual else [], limit=1)

    def test_batch_removes_only_observed_capsule_entries_under_all_guards(self):
        with Stubber(self.client) as stub:
            self.snapshot(stub)
            self.page(stub, ["ENTRY#BILLING#2026-11", "ENTRY#HISTORY#2026-11"], limit=2, truncated=True)
            stub.add_response("transact_write_items", {})
            self.assertEqual(self.store.step(self.plan, limit=2), {"state": "IN_PROGRESS", "entries_deleted": 2})
            stub.assert_no_pending_responses()
        operations, = self.calls
        guards = [entry["ConditionCheck"] for entry in operations[:5]]
        self.assertEqual({item["TableName"] for item in guards}, {
            self.store.auth, self.store.registry, self.store.progress, self.store.vault, self.store.capsule,
        })
        self.assertEqual([entry["Delete"]["Key"]["sk"]["S"] for entry in operations[5:]],
                         ["ENTRY#BILLING#2026-11", "ENTRY#HISTORY#2026-11"])

    def test_final_transaction_unlinks_both_metas_and_preserves_lock(self):
        with Stubber(self.client) as stub:
            self.snapshot(stub)
            self.page(stub, ["META"], limit=2)
            stub.add_response("transact_write_items", {})
            self.observe_absence(stub)
            self.assertEqual(self.store.step(self.plan, limit=2), {"state": "IDENTITY_PURGED"})
            stub.assert_no_pending_responses()
        operations, = self.calls
        self.assertEqual([item["Delete"]["TableName"] for item in operations[3:5]], [self.store.vault, self.store.capsule])
        self.assertEqual(operations[2]["Update"]["UpdateExpression"],
                         "SET identity_data_purged_request = :purged REMOVE vault_id")
        receipt = operations[-1]["Put"]["Item"]
        self.assertNotIn(self.plan.subject, repr(receipt))
        self.assertNotIn(self.plan.capsule_locator, repr(receipt))

    def test_missing_proof_and_unknown_capsule_item_block_all_mutations(self):
        with Stubber(self.client) as stub:
            self.snapshot(stub, proof=False)
            with self.assertRaisesRegex(IdentityPurgeConflict, "operational proof"):
                self.store.step(self.plan, limit=2)
            self.snapshot(stub)
            self.page(stub, ["UNREVIEWED"], limit=2)
            with self.assertRaisesRegex(IdentityPurgeConflict, "unknown Capsule"):
                self.store.step(self.plan, limit=2)
            stub.assert_no_pending_responses()
        self.assertEqual(self.calls, [])

    def test_existing_receipt_is_verified_without_repurging(self):
        with Stubber(self.client) as stub:
            self.snapshot(stub, emitted=True)
            self.observe_absence(stub)
            self.assertEqual(self.store.step(self.plan, limit=2), {"state": "IDENTITY_PURGED"})
            self.snapshot(stub, emitted=True)
            self.observe_absence(stub, residual=True)
            with self.assertRaisesRegex(IdentityPurgeConflict, "absence"):
                self.store.step(self.plan, limit=2)
            stub.assert_no_pending_responses()
        self.assertEqual(self.calls, [])

    def test_incomplete_meta_only_listing_does_not_remove_wrapped_key(self):
        with Stubber(self.client) as stub:
            self.snapshot(stub)
            self.page(stub, ["META"], limit=2, truncated=True)
            with self.assertRaisesRegex(IdentityPurgeConflict, "metadata-only"):
                self.store.step(self.plan, limit=2)
            stub.assert_no_pending_responses()
        self.assertEqual(self.calls, [])
