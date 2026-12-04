import unittest
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

from foodtech_business_api import s3_recovery_worker as worker
from foodtech_business_api.s3_recovery_journal import s3_recovery_plan_digest
from foodtech_business_api.s3_restore_verification import S3RecoveryPlan, S3RestoreInventory


class S3RecoveryWorkerTests(unittest.TestCase):
    def setUp(self):
        self.account = "123456789012"
        self.plan = S3RecoveryPlan("fixture-source", "fixture-restored", self.account, "sample/history/",
            datetime(2026, 11, 28, tzinfo=timezone.utc), ())
        self.key = f"arn:aws:kms:ap-southeast-2:{self.account}:key/22222222-2222-2222-2222-222222222222"
        self.env = {
            "AWS_EXECUTION_ENV": "AWS_ECS_FARGATE",
            "FOODTECH_S3_RECOVERY_ENABLED": "true",
            "FOODTECH_S3_RECOVERY_ROLE_ARN": f"arn:aws:iam::{self.account}:role/foodtech-s3-recovery-task-dev",
            "FOODTECH_S3_RECOVERY_SOURCE_BUCKET": self.plan.source_bucket,
            "FOODTECH_S3_RECOVERY_RESTORED_BUCKET": self.plan.restored_bucket,
            "FOODTECH_S3_RECOVERY_PREFIX": self.plan.prefix,
            "FOODTECH_S3_RECOVERY_ATTEMPT_ID": "11111111-1111-1111-1111-111111111111",
            "FOODTECH_S3_RECOVERY_RESTORE_AT": "2026-11-28T00:00:00Z",
            "FOODTECH_S3_RECOVERY_PLAN_DIGEST": s3_recovery_plan_digest(self.plan, self.key),
            "FOODTECH_S3_RECOVERY_MAPPING_KEY_ARN": f"arn:aws:kms:ap-southeast-2:{self.account}:key/33333333-3333-3333-3333-333333333333",
            "FOODTECH_S3_RECOVERY_RESTORED_KEY_ARN": self.key,
        }
        self.session = Mock()
        self.session.get_credentials.return_value = SimpleNamespace(method="container-role")
        self.clients = {service: Mock() for service in ("sts", "s3", "kms", "dynamodb")}
        self.session.client.side_effect = lambda service, **_: self.clients[service]
        self.clients["sts"].get_caller_identity.return_value = {
            "Account": self.account, "Arn": f"arn:aws:sts::{self.account}:assumed-role/foodtech-s3-recovery-task-dev/test",
        }

    def run_replay(self, env_changes=None):
        with patch.dict("os.environ", {**self.env, **(env_changes or {})}, clear=True), \
                patch.object(worker.boto3, "Session", return_value=self.session), \
                patch.object(worker, "plan_s3_recovery", return_value=self.plan) as plan, \
                patch.object(worker, "S3RecoveryJournal") as journal:
            journal.return_value.replay.return_value = S3RestoreInventory(0, 0)
            result = worker.configured_replay()
        return result, plan, journal

    def test_valid_role_and_reviewed_plan_reach_journal_with_single_attempt_s3(self):
        result, plan, journal = self.run_replay()
        self.assertEqual(result, S3RestoreInventory(0, 0))
        self.assertEqual(plan.call_args.kwargs["expected_owner"], self.account)
        self.assertEqual([call.args[0] for call in self.session.client.call_args_list], ["sts", "s3", "dynamodb", "kms"])
        s3_call = self.session.client.call_args_list[1]
        self.assertEqual(s3_call.kwargs["config"].retries["total_max_attempts"], 1)
        self.assertTrue(s3_call.kwargs["config"].ignore_configured_endpoint_urls)
        self.assertEqual(s3_call.kwargs["endpoint_url"], "https://s3.ap-southeast-2.amazonaws.com")
        journal.return_value.replay.assert_called_once_with(self.clients["s3"], plan=self.plan,
            restored_kms_key=self.key, attempt_id=self.env["FOODTECH_S3_RECOVERY_ATTEMPT_ID"])

    def test_same_run_bucket_names_choose_dedicated_journal(self):
        run = "11111111-1111-1111-1111-111111111112"
        self.plan = replace(self.plan, source_bucket=f"foodtech-rf-{run}-src-dev",
            restored_bucket=f"foodtech-rf-{run}-dst-dev", prefix="trial/restore-v1/")
        _, _, journal = self.run_replay({
            "FOODTECH_S3_RECOVERY_SOURCE_BUCKET": self.plan.source_bucket,
            "FOODTECH_S3_RECOVERY_RESTORED_BUCKET": self.plan.restored_bucket,
            "FOODTECH_S3_RECOVERY_PREFIX": self.plan.prefix,
            "FOODTECH_S3_RECOVERY_PLAN_DIGEST": s3_recovery_plan_digest(self.plan, self.key),
        })
        self.assertEqual(journal.call_args.kwargs["table_arn"],
            f"arn:aws:dynamodb:ap-southeast-2:{self.account}:table/foodtech-synrestore-{run}-journal")

    def test_invalid_role_or_credential_provider_stops_before_data(self):
        self.session.get_credentials.return_value = SimpleNamespace(method="env")
        with self.assertRaisesRegex(ValueError, "ECS task credentials"):
            self.run_replay()
        self.session.client.assert_not_called()
        self.session.get_credentials.return_value = SimpleNamespace(method="container-role")
        self.clients["sts"].get_caller_identity.return_value["Arn"] = "arn:aws:sts::123456789012:assumed-role/unrelated/test"
        with self.assertRaisesRegex(ValueError, "unexpected S3 recovery credentials"):
            self.run_replay()
        self.assertEqual([call.args[0] for call in self.session.client.call_args_list], ["sts"])

    def test_digest_mismatch_stops_before_journal_or_kms_access(self):
        with self.assertRaisesRegex(ValueError, "differs from the reviewed digest"):
            self.run_replay({"FOODTECH_S3_RECOVERY_PLAN_DIGEST": "a" * 64})
        self.assertEqual([call.args[0] for call in self.session.client.call_args_list], ["sts", "s3"])
