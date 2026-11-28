import unittest
import os
from contextlib import redirect_stdout
from io import StringIO
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from foodtech_business_api.deletion_writer_fence import VerifiedWriterFence
from foodtech_business_api.source_access_proof_worker import configured_worker, main, record_source_access
from foodtech_business_api.source_read_registrar import SourceGrantConflict


class SourceAccessProofWorkerTests(unittest.TestCase):
    def setUp(self):
        self.scope = {"subject": str(uuid4()), "request_id": str(uuid4()), "expected_epoch": 5}
        self.operations = Mock()
        self.operations.snapshot.return_value = VerifiedWriterFence(3, "withdrawal-7d-v1", "a" * 64)
        self.operations.capture.return_value = {"state": "CAPTURED", "writes": 1, "deletion_complete": False}
        store = object()
        self.fence = SimpleNamespace(store=store, snapshot=self.operations.snapshot)
        self.proof = SimpleNamespace(inventory=SimpleNamespace(store=store, capture=self.operations.capture),
                                     record_verified=self.operations.record_verified)

    def run_worker(self):
        return record_source_access(proof=self.proof, writer_fence=self.fence, max_writes=2, **self.scope)

    def test_captures_before_certifying_and_pins_evidence_to_the_held_fence(self):
        self.assertEqual(self.run_worker(), {"state": "SOURCE_ACCESS_VERIFIED", "checkpoint_writes": 1})
        self.operations.snapshot.assert_called_once_with(subject=self.scope["subject"],
                                                          request_id=self.scope["request_id"])
        self.operations.capture.assert_called_once_with(max_writes=2, **self.scope)
        self.operations.record_verified.assert_called_once_with(registry_version=3,
            policy_version="withdrawal-7d-v1", writer_fence_digest="a" * 64, **self.scope)
        self.assertEqual([call[0] for call in self.operations.mock_calls],
                         ["snapshot", "capture", "record_verified"])

    def test_missing_fence_and_partial_capture_cannot_record_evidence(self):
        self.operations.snapshot.return_value = None
        self.assertEqual(self.run_worker()["state"], "WAITING_FOR_WRITER_FENCE")
        self.operations.capture.assert_not_called()
        self.operations.snapshot.return_value = VerifiedWriterFence(3, "withdrawal-7d-v1", "a" * 64)
        self.operations.capture.return_value = {"state": "IN_PROGRESS", "writes": 2, "deletion_complete": False}
        self.assertEqual(self.run_worker(), {"state": "CAPTURING", "checkpoint_writes": 2})
        self.operations.record_verified.assert_not_called()

    def test_rejected_final_conditions_cannot_report_verified(self):
        self.operations.record_verified.side_effect = SourceGrantConflict("scope or fence changed")
        with self.assertRaises(SourceGrantConflict):
            self.run_worker()
        self.operations.capture.assert_called_once()

    def test_different_progress_store_is_rejected_before_any_access(self):
        self.fence.store = object()
        with self.assertRaisesRegex(ValueError, "same progress store"):
            self.run_worker()
        self.assertEqual(self.operations.mock_calls, [])

    def test_command_reports_only_proof_state_and_checkpoint_count(self):
        environment = {"FOODTECH_SOURCE_ACCESS_PROOF_SUBJECT": self.scope["subject"],
                       "FOODTECH_SOURCE_ACCESS_PROOF_REQUEST_ID": self.scope["request_id"],
                       "FOODTECH_SOURCE_ACCESS_PROOF_AUTH_EPOCH": str(self.scope["expected_epoch"])}
        output = StringIO()
        module = "foodtech_business_api.source_access_proof_worker"
        with (patch.dict(os.environ, environment, clear=True),
              patch(f"{module}.configured_worker", return_value=(self.proof, self.fence)),
              redirect_stdout(output)):
            self.assertEqual(main(), 0)
        self.assertEqual(output.getvalue(), '{"checkpoint_writes": 1, "state": "SOURCE_ACCESS_VERIFIED"}\n')

    def test_worker_rejects_a_different_task_role_before_contacting_storage(self):
        module = "foodtech_business_api.source_access_proof_worker"
        account = "123456789012"
        environment = {"FOODTECH_SOURCE_ACCESS_PROOF_ENABLED": "true", "AWS_EXECUTION_ENV": "AWS_ECS_FARGATE",
                       "FOODTECH_SOURCE_ACCESS_PROOF_ROLE_ARN":
                           f"arn:aws:iam::{account}:role/foodtech-source-access-proof-task-dev",
                       "FOODTECH_SOURCE_ACCESS_CHECKPOINT_KEY_ARN":
                           f"arn:aws:kms:ap-southeast-2:{account}:key/0123-abcd"}
        with patch.dict(os.environ, environment, clear=True), patch(f"{module}.boto3.Session") as session:
            session.return_value.get_credentials.return_value = SimpleNamespace(method="container-role")
            session.return_value.client.return_value.get_caller_identity.return_value = {
                "Account": account, "Arn": f"arn:aws:sts::{account}:assumed-role/other-role/synthetic",
            }
            with self.assertRaisesRegex(ValueError, "unexpected source access proof caller"):
                configured_worker()
        self.assertEqual([call.args[0] for call in session.return_value.client.call_args_list], ["sts"])
