import contextlib
import io
import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from foodtech_business_api import deletion_audit_resume_worker as worker
from foodtech_business_api.deletion_audit_chain import AuditChainHead


class DeletionAuditResumeWorkerTests(unittest.TestCase):
    def setUp(self):
        self.account = "123456789012"
        self.role = "foodtech-deletion-audit-publisher-dev"
        self.key = f"arn:aws:kms:ap-southeast-2:{self.account}:key/11111111-1111-4111-8111-111111111111"
        self.env = {
            "FOODTECH_DELETION_AUDIT_RESUME_ENABLED": "true",
            "AWS_EXECUTION_ENV": "AWS_ECS_FARGATE",
            "FOODTECH_DELETION_AUDIT_ROLE_ARN": f"arn:aws:iam::{self.account}:role/{self.role}",
            "FOODTECH_DELETION_AUDIT_STORAGE_KEY_ARN": self.key,
        }
        self.session = Mock()
        self.session.get_credentials.return_value = SimpleNamespace(method="container-role")
        self.clients = {service: Mock() for service in ("sts", "s3", "dynamodb")}
        self.session.client.side_effect = lambda service, **_: self.clients[service]
        self.clients["sts"].get_caller_identity.return_value = {
            "Account": self.account, "Arn": f"arn:aws:sts::{self.account}:assumed-role/{self.role}/test-session",
        }

    def test_checks_role_and_uses_exact_clients_to_resume_existing_command(self):
        with patch.dict(os.environ, self.env, clear=True), \
                patch.object(worker.boto3, "Session", return_value=self.session), \
                patch.object(worker, "DeletionAuditChain") as chain, \
                patch.object(worker, "DeletionAuditDispatcher") as dispatcher:
            head = AuditChainHead(3, "a" * 64)
            dispatcher.return_value.resume_pending.return_value = head
            self.assertEqual(worker.configured_resume(), head)
        chain.assert_called_once_with(self.clients["s3"], owner=self.account, storage_key_arn=self.key)
        dispatcher.assert_called_once_with(self.clients["dynamodb"], chain.return_value, owner=self.account)
        dispatcher.return_value.resume_pending.assert_called_once_with()
        dispatcher.return_value.publish_completed.assert_not_called()
        calls = self.session.client.call_args_list
        self.assertEqual([call.args[0] for call in calls], ["sts", "s3", "dynamodb"])
        self.assertEqual([call.kwargs["config"].retries["total_max_attempts"] for call in calls], [2, 1, 2])
        for call in calls:
            self.assertEqual(call.kwargs["endpoint_url"], f"https://{call.args[0]}.ap-southeast-2.amazonaws.com")
            self.assertTrue(call.kwargs["config"].ignore_configured_endpoint_urls)
            self.assertEqual(call.kwargs["config"].proxies, {})

    def test_invalid_configuration_stops_before_session(self):
        for key, invalid in (("AWS_EXECUTION_ENV", "AWS_ECS_EC2"),
                             ("FOODTECH_DELETION_AUDIT_RESUME_ENABLED", "false"),
                             ("FOODTECH_DELETION_AUDIT_ROLE_ARN", "wrong"),
                             ("FOODTECH_DELETION_AUDIT_STORAGE_KEY_ARN", self.key.replace(self.account, "000000000000"))):
            with self.subTest(key=key), patch.dict(os.environ, {**self.env, key: invalid}, clear=True), \
                    patch.object(worker.boto3, "Session") as session, self.assertRaises(ValueError):
                worker.configured_resume()
            session.assert_not_called()

    def test_wrong_credentials_or_assumed_role_do_not_open_service_clients(self):
        with patch.dict(os.environ, self.env, clear=True), \
                patch.object(worker.boto3, "Session", return_value=self.session):
            self.session.get_credentials.return_value = SimpleNamespace(method="env")
            with self.assertRaises(ValueError):
                worker.configured_resume()
            self.session.client.assert_not_called()
            self.session.get_credentials.return_value = SimpleNamespace(method="container-role")
            self.clients["sts"].get_caller_identity.return_value["Arn"] = "arn:aws:sts::123456789012:assumed-role/other/test"
            with self.assertRaises(ValueError):
                worker.configured_resume()
            self.assertEqual([call.args[0] for call in self.session.client.call_args_list], ["sts"])

    def test_exit_result_reports_counts_and_suppresses_sensitive_exception_details(self):
        for value, count in ((None, 0), (AuditChainHead(7, "a" * 64), 1)):
            with patch.object(worker, "configured_resume", return_value=value), \
                    patch.object(worker, "deadline", return_value=contextlib.nullcontext()) as deadline, \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(worker.main(), 0)
            deadline.assert_called_once_with(120)
            self.assertEqual(output.getvalue().strip(), f'{{"resumed": {count}}}')
        with patch.object(worker, "configured_resume", side_effect=RuntimeError("synthetic-sensitive-detail")), \
                contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(worker.main(), 1)
        self.assertNotIn("synthetic-sensitive-detail", errors.getvalue())

    def test_delivery_requires_enabled_receipt_and_never_resumes_another_command(self):
        receipt = "c" * 64
        enabled = {**self.env, "FOODTECH_DELETION_AUDIT_OUTBOX_ENABLED": "true"}
        for env, value in ((self.env, receipt), (enabled, "bad-receipt")):
            with patch.dict(os.environ, env, clear=True), patch.object(worker.boto3, "Session") as session:
                with self.assertRaises(ValueError):
                    worker.configured_resume(value)
                session.assert_not_called()
        with patch.dict(os.environ, enabled, clear=True), \
                patch.object(worker.boto3, "Session", return_value=self.session), \
                patch.object(worker, "DeletionAuditChain"), \
                patch.object(worker, "DeletionAuditDispatcher") as dispatcher, \
                patch.object(worker, "DeletionAuditOutbox") as outbox:
            head = AuditChainHead(3, "a" * 64)
            outbox.return_value.deliver.return_value = head
            self.assertEqual(worker.configured_resume(receipt), head)
        outbox.assert_called_once_with(self.clients["dynamodb"], account=self.account,
                                       publisher=dispatcher.return_value)
        outbox.return_value.deliver.assert_called_once_with(receipt)
        dispatcher.return_value.resume_pending.assert_not_called()

    def test_cli_delivers_only_the_supplied_receipt_and_never_prints_it(self):
        receipt = "d" * 64
        with patch.object(worker, "configured_resume", return_value=AuditChainHead(1, "a" * 64)) as run, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(worker.main(["--receipt", receipt]), 0)
        run.assert_called_once_with(receipt)
        self.assertEqual(output.getvalue().strip(), '{"delivered": 1}')
        with patch.object(worker, "configured_resume") as run, contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(worker.main(["--receipt", receipt, "extra"]), 1)
        run.assert_not_called()
        self.assertNotIn(receipt, errors.getvalue())
