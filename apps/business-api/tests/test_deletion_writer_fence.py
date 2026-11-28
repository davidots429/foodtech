import unittest
from uuid import uuid4

import boto3
from botocore.stub import Stubber

from foodtech_business_api.deletion_progress import DeletionProgressStore
from foodtech_business_api.deletion_writer_fence import DeletionWriterFence


class DeletionWriterFenceTests(unittest.TestCase):
    def setUp(self):
        self.client = boto3.client("dynamodb", region_name="ap-southeast-2", aws_access_key_id="synthetic",
                                   aws_secret_access_key="synthetic")
        self.store = DeletionProgressStore(auth_table="auth", registry_table="registry", progress_table="progress",
                                           client=self.client)
        self.scope = {"subject": str(uuid4()), "request_id": str(uuid4())}
        self.fence = DeletionWriterFence(self.store)
        request_id = self.scope["request_id"]
        self.auth = {"pk": "USER#" + self.scope["subject"], "suspended": True, "deletion_lock_request": request_id}
        self.registry = {"pk": "REGISTRY", "sk": "REQ#" + request_id, "status": "DELETING", "request_id": request_id,
                         "version": 2, "policy_version": "withdrawal-7d-v1"}
        self.row = {"pk": "DELETION_ATTESTATION#WRITER_FENCE#" + request_id, "sk": "VERIFIED",
                    "state": "HELD", "registry_version": 2, "policy_version": "withdrawal-7d-v1",
                    "verification_digest": "a" * 64}

    def snapshot(self, stub, records):
        stub.add_response("transact_get_items", {"Responses": [
            {} if record is None else {"Item": self.store._encode(record)} for record in records
        ]})

    def test_matches_explicit_key_and_versions_in_one_atomic_read(self):
        calls = []
        self.client.meta.events.register("before-parameter-build.dynamodb.TransactGetItems",
                                         lambda params, **_: calls.append(params["TransactItems"]))
        with Stubber(self.client) as stub:
            self.snapshot(stub, [self.auth, self.registry, self.row])
            self.assertTrue(self.fence.held(**self.scope))
            stub.assert_no_pending_responses()
        reads, = calls
        self.assertEqual([action["Get"]["TableName"] for action in reads], ["auth", "registry", "progress"])
        for action, item in zip(reads, [self.auth, self.registry, self.row], strict=True):
            key = {field: item[field] for field in ("pk", "sk") if field in item}
            self.assertEqual(action["Get"]["Key"], self.store._encode(key))

    def test_absent_stale_released_or_reconciling_scope_stays_blocked(self):
        with Stubber(self.client) as stub:
            for records in ([self.auth, self.registry, None],
                            [self.auth, self.registry, self.row | {"registry_version": 1}],
                            [self.auth, self.registry, self.row | {"policy_version": "older"}],
                            [self.auth, self.registry, self.row | {"state": "RELEASED"}],
                            [self.auth, self.registry | {"reconciliation_hold_until": 100}, self.row],
                            [self.auth | {"suspended": False}, self.registry, self.row]):
                self.snapshot(stub, records)
                self.assertFalse(self.fence.held(**self.scope))
            stub.assert_no_pending_responses()
