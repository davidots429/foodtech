"""Make sure only the pinned Fargate runtime dispatches a bounded verification."""
import hashlib
import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from foodtech_business_api import s3_recovery_verification_worker as worker


class VerificationWorkerTests(unittest.TestCase):
    def setUp(self):
        manifest = '{"reviewed":"synthetic manifest"}'
        self.environment = {
            "AWS_EXECUTION_ENV": "AWS_ECS_FARGATE", "FOODTECH_S3_VERIFY_ENABLED": "true",
            "FOODTECH_S3_VERIFY_MANIFEST": manifest,
            "FOODTECH_S3_VERIFY_MANIFEST_SHA256": hashlib.sha256(manifest.encode()).hexdigest(),
            "FOODTECH_S3_VERIFY_MAX_BYTES": "1048576",
        }
        self.account = "123456789012"
        self.identity = {"Account": self.account,
            "Arn": f"arn:aws:sts::{self.account}:assumed-role/foodtech-s3-recovery-verify-task-dev/session"}
        self.clients = {service: Mock() for service in ("sts", "dynamodb", "s3", "kms")}
        self.clients["sts"].get_caller_identity.return_value = self.identity
        self.scope = SimpleNamespace(account=self.account, verify=Mock(return_value={"status": "STORE_PROVENANCE_VERIFIED"}))
        self.session = Mock()
        self.session.get_credentials.return_value = SimpleNamespace(method="container-role")
        self.session.client.side_effect = lambda service, **_: self.clients[service]

    def test_task_requires_exact_role_and_passes_reviewed_bound(self):
        with patch.dict(os.environ, self.environment, clear=True), \
                patch.object(worker.boto3, "Session", return_value=self.session), \
                patch.object(worker.RecoveryStoreSet, "from_manifest", return_value=self.scope) as parse:
            result = worker.verify_configured()
        parse.assert_called_once_with({"reviewed": "synthetic manifest"})
        self.assertEqual(result["status"], "STORE_PROVENANCE_VERIFIED")
        self.scope.verify.assert_called_once_with(dynamodb=self.clients["dynamodb"], kms=self.clients["kms"],
                                                 s3=self.clients["s3"], max_object_bytes=1048576)
        for call in self.session.client.call_args_list:
            service, = call.args
            self.assertEqual(call.kwargs["endpoint_url"], f"https://{service}.ap-southeast-2.amazonaws.com")
            self.assertTrue(call.kwargs["config"].ignore_configured_endpoint_urls)
            self.assertEqual(call.kwargs["config"].retries["total_max_attempts"], 1)
            self.assertEqual(call.kwargs["config"].response_checksum_validation, "when_required")

    def test_rejects_disabled_wrong_platform_manifest_digest_and_invalid_byte_cap(self):
        for change in ({"FOODTECH_S3_VERIFY_ENABLED": "false"}, {"AWS_EXECUTION_ENV": "AWS_ECS_EC2"},
                       {"FOODTECH_S3_VERIFY_MANIFEST": "tampered"}, {"FOODTECH_S3_VERIFY_MAX_BYTES": "0"},
                       {"FOODTECH_S3_VERIFY_MAX_BYTES": "1000000000"}):
            with self.subTest(change=change), patch.dict(os.environ, {**self.environment, **change}, clear=True), \
                    patch.object(worker.boto3, "Session") as factory:
                with self.assertRaises(ValueError):
                    worker.verify_configured()
                factory.assert_not_called()

    def test_rejects_profile_credentials_before_sts(self):
        self.session.get_credentials.return_value = SimpleNamespace(method="sso")
        with patch.dict(os.environ, self.environment, clear=True), \
                patch.object(worker.boto3, "Session", return_value=self.session), \
                patch.object(worker.RecoveryStoreSet, "from_manifest", return_value=self.scope):
            with self.assertRaisesRegex(ValueError, "ECS task credentials"):
                worker.verify_configured()
        self.session.client.assert_not_called()
        self.scope.verify.assert_not_called()

    def test_dedicated_module_only_uses_synthetic_s3_dispatch(self):
        import runpy

        with patch.object(worker, "main", return_value=0) as main, self.assertRaises(SystemExit) as result:
            runpy.run_module("foodtech_business_api.s3_recovery_synthetic_verification_worker", run_name="__main__")
        self.assertEqual(result.exception.code, 0)
        main.assert_called_once_with(synthetic_s3_only=True)

    def test_s3_only_dispatch_reuses_exact_role_and_has_no_ordinary_fallback(self):
        self.scope.fixture_id = "reviewed-fixture"
        self.scope.max_steps = 10
        self.scope.verify_synthetic_s3_leg = Mock(return_value={"status": "SYNTHETIC_S3_LEG_VERIFIED"})
        with patch.dict(os.environ, self.environment, clear=True), \
                patch.object(worker.boto3, "Session", return_value=self.session) as factory, \
                patch.object(worker.RecoveryStoreSet, "from_manifest", return_value=self.scope):
            self.assertEqual(worker.verify_configured(synthetic_s3_only=True)["status"], "SYNTHETIC_S3_LEG_VERIFIED")
            self.scope.verify_synthetic_s3_leg.assert_called_once_with(dynamodb=self.clients["dynamodb"],
                kms=self.clients["kms"], s3=self.clients["s3"], max_object_bytes=1048576)
            factory.reset_mock()
            self.scope.fixture_id = None
            with self.assertRaisesRegex(ValueError, "bounded synthetic"):
                worker.verify_configured(synthetic_s3_only=True)
            factory.assert_not_called()
        self.scope.verify.assert_not_called()

    def test_rejects_replayer_and_foreign_account_before_data_access(self):
        for identity in ({**self.identity, "Account": "999999999999"},
                         {**self.identity, "Arn": self.identity["Arn"].replace("-verify-task-", "-task-")}):
            self.clients["sts"].get_caller_identity.return_value = identity
            with self.subTest(identity=identity), patch.dict(os.environ, self.environment, clear=True), \
                    patch.object(worker.boto3, "Session", return_value=self.session), \
                    patch.object(worker.RecoveryStoreSet, "from_manifest", return_value=self.scope):
                self.session.client.reset_mock()
                with self.assertRaisesRegex(ValueError, "unexpected S3 verification"):
                    worker.verify_configured()
                self.assertEqual([call.args for call in self.session.client.call_args_list], [("sts",)])
        self.scope.verify.assert_not_called()
