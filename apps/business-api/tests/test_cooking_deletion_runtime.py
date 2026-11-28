import json
import os
import unittest
from contextlib import redirect_stdout
from io import StringIO
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from foodtech_business_api.cooking_deletion_runtime import compose_cleanup, configured_worker, main, run_pass


class CookingDeletionRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.scope = dict(subject=str(uuid4()), request_id=str(uuid4()))

    def test_composed_worker_stops_before_owner_recovery_if_fence_absent(self):
        progress = Mock(auth_table="auth", registry_table="registry", progress_table="progress")
        progress.load_checkpoint.return_value = None
        progress.client.transact_get_items.return_value = {"Responses": [{}, {}, {}]}
        recovery = Mock(store=progress)
        worker = compose_cleanup(source_table=Mock(), progress=progress, cipher=Mock(), recovery=recovery)

        for domain in (worker.profile, worker.job, worker.meal, worker.aggregate):
            self.assertIs(domain.writer_fence, worker.writer_fence)
            self.assertIs(domain.recovery, recovery)
            self.assertIs(domain.coordinator.store, progress)
        self.assertEqual(run_pass(worker, **self.scope, limit=5, max_steps=10), {
            "phase": "QUIESCENCE", "steps": 1, "blockers": ["writer_quiescence_required"],
            "deletion_complete": False,
        })
        recovery.use_locked.assert_not_called()
        progress.save_checkpoint.assert_not_called()
        progress.client.transact_write_items.assert_not_called()

    def test_composed_worker_captures_first_page_with_matching_lock_and_fence(self):
        progress = Mock(auth_table="auth", registry_table="registry", progress_table="progress")
        progress._encode.side_effect = lambda fields: {key: {"S": value} for key, value in fields.items()}
        progress.load_checkpoint.return_value = None
        subject, request = self.scope["subject"], self.scope["request_id"]
        encoded = progress._encode
        progress.client.transact_get_items.return_value = {"Responses": [
            {"Item": {**encoded({"pk": "USER#" + subject, "deletion_lock_request": request}),
                      "suspended": {"BOOL": True}}},
            {"Item": {**encoded({"pk": "REGISTRY", "sk": "REQ#" + request, "request_id": request,
                                 "status": "DELETING", "policy_version": "v1"}), "version": {"N": "3"}}},
            {"Item": {**encoded({"pk": "DELETION_ATTESTATION#WRITER_FENCE#" + request, "sk": "VERIFIED",
                                 "state": "HELD", "policy_version": "v1", "verification_digest": "a" * 64}),
                      "registry_version": {"N": "3"}}},
        ]}
        recovery = Mock(store=progress)

        def use_locked(*, authenticated_subject, request_id, action):
            self.assertEqual((authenticated_subject, request_id), (subject, request))
            action(b"synthetic", b"synthetic")
            return {"status": "DELETING"}

        recovery.use_locked.side_effect = use_locked
        source = Mock(spec=["name", "table_arn", "scan"])
        source.name, source.table_arn = "cooking", "arn:synthetic"
        source.scan.return_value = {"Items": [], "ScannedCount": 1}
        worker = compose_cleanup(source_table=source, progress=progress, cipher=Mock(source_table_arn="arn:synthetic"),
                                 recovery=recovery)
        self.assertEqual(run_pass(worker, **self.scope, limit=5, max_steps=1), {
            "phase": "PROFILE", "steps": 1, "blockers": [], "deletion_complete": False,
        })
        source.scan.assert_called_once()
        checkpoints = {call.kwargs["domain"]: json.loads(call.kwargs["checkpoint"])
                       for call in progress.save_checkpoint.call_args_list}
        self.assertTrue(checkpoints["PROFILE_INVENTORY"]["complete"])
        self.assertEqual(checkpoints["PROFILE_COORDINATOR"]["phase"], "DELETE")
        progress.client.transact_write_items.assert_not_called()

    def test_pass_stops_on_shared_source_or_residual_without_exposing_data(self):
        for flag in ("source_ownership_required", "residual_found"):
            worker = Mock()
            worker.step.side_effect = ({"phase": "JOB"}, {"phase": "JOB", flag: True, "unexpected": "private"})
            result = run_pass(worker, **self.scope, limit=3, max_steps=5)
            self.assertEqual(result, {"phase": "JOB", "steps": 2, "blockers": [flag], "deletion_complete": False})
            self.assertEqual(worker.step.call_count, 2)
            worker.step.assert_called_with(authenticated_subject=self.scope["subject"],
                                           request_id=self.scope["request_id"], limit=3)

    def test_pass_is_bounded_and_verification_does_not_report_deletion_complete(self):
        worker = Mock()
        worker.step.return_value = {"phase": "AGGREGATES"}
        self.assertEqual(run_pass(worker, **self.scope, limit=3, max_steps=2)["steps"], 2)
        self.assertEqual(worker.step.call_count, 2)
        worker.step.return_value = {"phase": "VERIFYING"}
        self.assertEqual(run_pass(worker, **self.scope, limit=3, max_steps=2), {
            "phase": "VERIFYING", "steps": 1, "blockers": [], "deletion_complete": False,
        })

    def test_command_outputs_only_safe_phase_and_counts(self):
        environment = {"FOODTECH_COOKING_DELETION_SUBJECT": self.scope["subject"],
                       "FOODTECH_COOKING_DELETION_REQUEST_ID": self.scope["request_id"]}
        worker = Mock()
        worker.step.return_value = {"phase": "VERIFYING", "domain_phase": "private"}
        output = StringIO()
        module = "foodtech_business_api.cooking_deletion_runtime"
        with (patch.dict(os.environ, environment, clear=True),
              patch(f"{module}.configured_worker", return_value=worker),
              redirect_stdout(output)):
            self.assertEqual(main(), 0)
        self.assertEqual(output.getvalue(),
            '{"blockers": [], "deletion_complete": false, "phase": "VERIFYING", "steps": 1}\n')

    def test_wrong_task_role_is_rejected_before_storage_or_kms_access(self):
        account = "123456789012"
        key_prefix = f"arn:aws:kms:ap-southeast-2:{account}:key/"
        environment = {
            "FOODTECH_COOKING_DELETION_ENABLED": "true",
            "AWS_EXECUTION_ENV": "AWS_ECS_FARGATE",
            "FOODTECH_COOKING_DELETION_ROLE_ARN": f"arn:aws:iam::{account}:role/foodtech-cooking-deletion-task-dev",
            "FOODTECH_COOKING_DELETION_CHECKPOINT_KEY_ARN": key_prefix + str(uuid4()),
            "FOODTECH_COOKING_DELETION_REGISTRY_KEY_ARN": key_prefix + str(uuid4()),
        }
        module = "foodtech_business_api.cooking_deletion_runtime"
        with patch.dict(os.environ, environment, clear=True), patch(f"{module}.boto3.Session") as session:
            session.return_value.get_credentials.return_value = SimpleNamespace(method="container-role")
            session.return_value.client.return_value.get_caller_identity.return_value = {
                "Account": account, "Arn": f"arn:aws:sts::{account}:assumed-role/wrong-role/opaque",
            }
            with self.assertRaisesRegex(ValueError, "unexpected cooking cleanup caller"):
                configured_worker()
        self.assertEqual([call.args[0] for call in session.return_value.client.call_args_list], ["sts"])
        session.return_value.resource.assert_not_called()
