import contextlib
import io
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from foodtech_business_api import withdrawal_due_worker as worker
from foodtech_business_api import withdrawal_expiry_worker as synthetic


class WithdrawalDueWorkerTests(unittest.TestCase):
    def setUp(self):
        self.role_id = "AROA" + "D" * 17
        self.key = f"arn:aws:kms:{worker.REGION}:{worker.ACCOUNT}:key/{uuid4()}"
        self.env = {
            "AWS_EXECUTION_ENV": "AWS_ECS_FARGATE", "AWS_REGION": worker.REGION, "FOODTECH_STAGE": "dev",
            worker.PREFIX + "ENABLED": "true", worker.PREFIX + "ROLE_ARN": worker.ROLE_ARN,
            worker.PREFIX + "ROLE_ID": self.role_id, worker.PREFIX + "LOCATOR_KEY_ARN": self.key,
        }

    def run_worker(self, env):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(stdout),
              contextlib.redirect_stderr(stderr)):
            status = worker.main()
        return status, stdout.getvalue(), stderr.getvalue()

    def test_requires_exact_development_mode_and_dedicated_role_inputs(self):
        with patch.object(worker, "_dispatcher") as dispatcher:
            for modified in ({}, {**self.env, "AWS_EXECUTION_ENV": "AWS_ECS_EC2"},
                             {**self.env, "AWS_REGION": "us-east-1"},
                             {**self.env, "FOODTECH_STAGE": "prod"},
                             {**self.env, worker.PREFIX + "ROLE_ARN": synthetic.ROLE_ARN},
                             {**self.env, worker.PREFIX + "ROLE_ID": "forbidden-role"},
                             {**self.env, worker.PREFIX + "LOCATOR_KEY_ARN": self.key.replace(worker.ACCOUNT, "123456789012")}):
                status, stdout, stderr = self.run_worker(modified)
                self.assertEqual((status, stdout), (2, ""))
                self.assertIn("configuration", stderr)
                self.assertNotIn(self.key, stderr)
            dispatcher.assert_not_called()

    def test_reports_only_counts_and_calls_the_pass_once(self):
        with patch.object(worker, "_dispatcher") as dispatcher, patch.object(worker.signal, "alarm") as alarm:
            run = dispatcher.return_value.dispatch_due_pass
            run.return_value = {"counts": {"LOCKED": 1}, "pages": 2, "truncated": False, "ignored": self.key}
            status, stdout, stderr = self.run_worker(self.env)
            self.assertEqual((status, stderr), (0, ""))
            self.assertEqual(json.loads(stdout), {"counts": {"LOCKED": 1}, "pages": 2, "truncated": False,
                                                  "deletion_complete": False})
            dispatcher.assert_called_once_with(self.role_id, self.key, role_name=worker.ROLE_NAME)
            run.assert_called_once_with(page_size=20, max_pages_per_state=3)
            self.assertEqual([invocation.args[0] for invocation in alarm.call_args_list], [60, 0])

    def test_incomplete_pass_and_uncertain_write_are_reported_as_incomplete(self):
        with patch.object(worker, "_dispatcher") as dispatcher:
            run = dispatcher.return_value.dispatch_due_pass
            for counts, truncated in (({"LOCKED": 1}, True), ({"RECOVERY_REQUIRED": 1}, False),
                                      ({"BLOCKED": 1}, False), ({"RECONCILIATION_REQUIRED": 1}, False)):
                run.return_value = {"counts": counts, "pages": 2, "truncated": truncated}
                status, stdout, stderr = self.run_worker(self.env)
                self.assertEqual((status, stderr), (1, ""))
                self.assertEqual(json.loads(stdout)["counts"], counts)
                self.assertFalse(json.loads(stdout)["deletion_complete"])
            run.side_effect = TimeoutError(self.key)
            status, stdout, stderr = self.run_worker(self.env)
            self.assertEqual((status, stdout), (1, ""))
            self.assertNotIn(self.key, stderr)

    def test_synthetic_role_or_other_role_id_never_opens_data_clients(self):
        session = Mock()
        session.get_credentials.return_value = SimpleNamespace(method="container-role")
        sts = session.client.return_value
        arn = f"arn:aws:sts::{worker.ACCOUNT}:assumed-role/{worker.ROLE_NAME}/task"
        with patch.object(synthetic.boto3, "Session", return_value=session):
            for raw in ({"Arn": arn.replace(worker.ROLE_NAME, synthetic.ROLE_NAME), "UserId": self.role_id + ":task"},
                        {"Arn": arn, "UserId": "OTHER:task"}):
                sts.get_caller_identity.return_value = {"Account": worker.ACCOUNT, **raw}
                status, stdout, stderr = self.run_worker(self.env)
                self.assertEqual((status, stdout), (1, ""))
                self.assertNotIn(arn, stderr)
            self.assertEqual([call.args[0] for call in session.client.call_args_list], ["sts", "sts"])
            session.resource.assert_not_called()

    def test_rejects_unexpected_outcome_fields_as_counters(self):
        with patch.object(worker, "_dispatcher") as dispatcher:
            dispatcher.return_value.dispatch_due_pass.return_value = {
                "counts": {self.key: 1}, "pages": 2, "truncated": False,
            }
            status, stdout, stderr = self.run_worker(self.env)
            self.assertEqual((status, stdout), (1, ""))
            self.assertNotIn(self.key, stderr)

    def test_deadline_is_not_swallowed_by_nested_candidate_handler(self):
        with patch.object(worker, "_dispatcher") as dispatcher:
            run = dispatcher.return_value.dispatch_due_pass

            def invoke():
                try:
                    worker._expire()
                except Exception:
                    self.fail("deadline was consumed by a candidate handler")

            run.side_effect = invoke
            status, stdout, stderr = self.run_worker(self.env)
            self.assertEqual((status, stdout), (1, ""))
            self.assertIn("not confirmed", stderr)
            run.assert_called_once_with(page_size=20, max_pages_per_state=3)
