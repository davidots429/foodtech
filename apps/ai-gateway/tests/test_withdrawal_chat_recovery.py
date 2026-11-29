from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
import signal
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from foodtech_ai_gateway import reservation_recovery_runtime as runtime, withdrawal_chat_recovery as command
from foodtech_ai_gateway.registry import RegistryConflict


class WithdrawalChatCommandTests(unittest.TestCase):
    def setUp(self):
        self.subject = "synthetic-customer"
        self.request = str(uuid4())
        self.execution = str(uuid4())
        self.role = f"arn:aws:iam::123456789012:role/{command.ROLE_NAME}"
        self.config = {command.PREFIX + name: value for name, value in {
            "ENABLED": "true", "ROLE_ARN": self.role, "SUBJECT": self.subject,
            "REQUEST_ID": self.request, "EXECUTION_ID": self.execution, "LOCKED_EPOCH": "9", "MAX_SECONDS": "35",
        }.items()}

    def run_command(self, registry_factory, config=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, self.config if config is None else config, clear=True), \
                patch.object(command, "registry_factory", registry_factory), patch.object(command.signal, "alarm") as alarm, \
                redirect_stdout(stdout), redirect_stderr(stderr):
            previous = signal.getsignal(signal.SIGALRM)
            status = command.main()
            self.assertEqual(signal.getsignal(signal.SIGALRM), previous)
        return status, stdout.getvalue(), stderr.getvalue(), [args.args[0] for args in alarm.call_args_list]

    def test_command_targets_one_execution_and_never_reports_deletion_complete(self):
        for confirmed in (True, False):
            with self.subTest(confirmed=confirmed):
                factory = Mock()
                recovery = factory.return_value.return_value.reconcile_withdrawn_customer_chat
                recovery.return_value = confirmed
                status, output, errors, alarms = self.run_command(factory)
                self.assertEqual((status, errors, alarms), (0 if confirmed else 1, "", [35, 0]))
                self.assertEqual(json.loads(output), {"recovered": confirmed, "deletion_complete": False})
                factory.assert_called_once_with(role_name=command.ROLE_NAME, role_arn=self.role)
                recovery.assert_called_once_with(self.execution, subject=self.subject, request_id=self.request,
                    deletion_registry_table="foodtech-deletion-registry-dev", expected_locked_epoch=9)
                for identifier in (self.subject, self.execution, self.request):
                    self.assertNotIn(identifier, output)

    def test_disabled_malformed_or_out_of_bounds_configuration_fails_before_role_check(self):
        for name, value in (("ENABLED", "false"), ("SUBJECT", "bad#scope"), ("EXECUTION_ID", self.execution.upper()),
                            ("REQUEST_ID", "wrong"), ("LOCKED_EPOCH", "9223372036854775808"),
                            ("LOCKED_EPOCH", "-1"), ("MAX_SECONDS", "121"), ("MAX_SECONDS", "9")):
            with self.subTest(name=name, value=value):
                factory = Mock()
                status, output, errors, alarms = self.run_command(factory, {**self.config, command.PREFIX + name: value})
                self.assertEqual((status, output, alarms), (2, "", []))
                self.assertIn("scope and bounds", errors)
                factory.assert_not_called()

    def test_conflict_and_timeout_do_not_report_success_or_retry(self):
        for failure in ("conflict", "timeout"):
            with self.subTest(failure=failure):
                factory = Mock()
                recovery = factory.return_value.return_value.reconcile_withdrawn_customer_chat

                def fail(*_args, **_kwargs):
                    if failure == "timeout":
                        signal.raise_signal(signal.SIGALRM)
                    raise RegistryConflict(self.execution)

                recovery.side_effect = fail
                status, output, errors, alarms = self.run_command(factory)
                self.assertEqual((status, output, alarms), (1, "", [35, 0]))
                self.assertIn("not confirmed", errors)
                self.assertNotIn(self.execution, errors)
                recovery.assert_called_once()

    def test_recovery_requires_exact_fargate_role_before_opening_dynamodb(self):
        wrong_role = "foodtech-external-dispatch-recovery-task-dev"
        with patch.dict(os.environ, {"AWS_EXECUTION_ENV": "AWS_ECS_FARGATE"}, clear=True), \
                patch.object(runtime.boto3, "Session") as open_session, patch.object(runtime, "DynamoRegistry") as registry:
            session = open_session.return_value
            sts = Mock()
            ddb = Mock()
            session.client.side_effect = lambda service, **_kwargs: sts if service == "sts" else ddb
            session.get_credentials.return_value = SimpleNamespace(method="env")
            with self.assertRaisesRegex(ValueError, "reviewed recovery role"):
                runtime.registry_factory(role_name=command.ROLE_NAME,
                    role_arn=f"arn:aws:iam::123456789012:role/{wrong_role}")
            open_session.assert_not_called()
            with self.assertRaisesRegex(ValueError, "ECS task credentials"):
                runtime.registry_factory(role_name=command.ROLE_NAME, role_arn=self.role)
            session.client.assert_not_called()

            session.get_credentials.return_value = SimpleNamespace(method="container-role")
            sts.get_caller_identity.return_value = {"Account": "123456789012",
                "Arn": f"arn:aws:sts::123456789012:assumed-role/{wrong_role}/task"}
            with self.assertRaisesRegex(ValueError, "unexpected recovery caller"):
                runtime.registry_factory(role_name=command.ROLE_NAME, role_arn=self.role)
            session.resource.assert_not_called()
            session.client.assert_called_once()
            sts.get_caller_identity.return_value["Arn"] = f"arn:aws:sts::123456789012:assumed-role/{command.ROLE_NAME}/task"
            runtime.registry_factory(role_name=command.ROLE_NAME, role_arn=self.role)("2026-11")
            registry.assert_called_once_with("foodtech-ai-execution-registry-dev", "2026-11",
                resource=session.resource.return_value, client=ddb, auth_table="foodtech-auth-sessions-dev")
            self.assertEqual([call.kwargs["endpoint_url"] for call in session.client.call_args_list],
                ["https://sts.ap-southeast-2.amazonaws.com", "https://sts.ap-southeast-2.amazonaws.com",
                 "https://dynamodb.ap-southeast-2.amazonaws.com"])
