import contextlib
import copy
import io
import json
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import boto3
from botocore.response import StreamingBody
from botocore.stub import Stubber

from foodtech_business_api import recovery_store_preflight as command
from foodtech_business_api.dynamodb_restore_verification import DynamoRestoreVerificationError
from foodtech_business_api.s3_recovery_journal import S3RecoveryJournalConflict, s3_recovery_plan_digest
from foodtech_business_api.s3_restore_verification import (
    S3RecoveryPlan, S3RecoveryStep, S3RecoveryVersionMapping, S3RestoreVerificationError,
)


class RecoveryStorePreflightTests(unittest.TestCase):
    def setUp(self):
        self.owner = "123456789012"
        self.recovery = "6a3302b5-e5a3-4c36-8d4e-635a7ed9676c"
        self.arn = f"arn:aws:dynamodb:ap-southeast-2:{self.owner}:table/"
        self.manifest = {
            "account": self.owner, "recovery_id": self.recovery, "restore_at": "2026-11-29T00:01:04Z",
            "tables": {purpose: {"source_arn": f"{self.arn}foodtech-{name}-dev",
                                  "restored_arn": f"{self.arn}foodtech-{name}-restore-{self.recovery}"}
                       for purpose, name in {"identity_vault": "identity-vault", "link_capsule": "link-capsule",
                                             "billing_ledger": "billing-ledger", "auth": "auth-sessions"}.items()},
            "s3": {"source_bucket": "foodtech-prompts-dev", "restored_bucket": "foodtech-prompts-restore-dev",
                   "prefix": "trial/", "journal_attempt_id": self.recovery,
                   "mapping_key_arn": f"arn:aws:kms:ap-southeast-2:{self.owner}:key/{self.recovery}",
                   "restored_key_arn": f"arn:aws:kms:ap-southeast-2:{self.owner}:key/6a3302b5-e5a3-4c36-8d4e-635a7ed9676d",
                   "max_steps": 10},
        }
        self.versions = (S3RecoveryVersionMapping("trial/prompt", "original", "copy"),
                         S3RecoveryVersionMapping("trial/prompt", "marker", "marker-copy"))
        self.plan = S3RecoveryPlan("foodtech-prompts-dev", "foodtech-prompts-restore-dev", self.owner, "trial/",
            datetime.fromisoformat(self.manifest["restore_at"]),
            (S3RecoveryStep("trial/prompt", "original", False), S3RecoveryStep("trial/prompt", "marker", True)))
        self.manifest["s3"]["replay_plan_digest"] = s3_recovery_plan_digest(
            self.plan, self.manifest["s3"]["restored_key_arn"])
        self.scope = command.RecoveryStoreSet.from_manifest(self.manifest)
        self.ddb, self.s3 = (boto3.client(service, region_name=command.REGION, aws_access_key_id="synthetic",
                             aws_secret_access_key="synthetic") for service in ("dynamodb", "s3"))

    def table_history(self, stub, *, shift_last=False):
        for index, (source, target) in enumerate(self.scope.tables, 1):
            stamp = self.scope.restore_at
            if shift_last and index == len(self.scope.tables):
                stamp += timedelta(seconds=1)
            stub.add_response("describe_table", {"Table": {"TableArn": target, "TableStatus": "ACTIVE",
                "RestoreSummary": {"SourceTableArn": source, "RestoreDateTime": stamp, "RestoreInProgress": False}}},
                {"TableName": target})

    def object_history(self, stub, *, include_future=False, source_only=False):
        for bucket, ids in ((self.scope.source_bucket, ("original", "marker")),
                            (self.scope.restored_bucket, ("copy", "marker-copy"))):
            args = {"Bucket": bucket, "ExpectedBucketOwner": self.owner}
            stub.add_response("get_bucket_versioning", {"Status": "Enabled"}, args)
            old = {"Key": "trial/prompt", "VersionId": ids[0], "IsLatest": False,
                   "LastModified": self.scope.restore_at - timedelta(seconds=1)}
            marker = {**old, "VersionId": ids[1], "LastModified": self.scope.restore_at, "IsLatest": True}
            page = {"IsTruncated": False, "Versions": [old], "DeleteMarkers": [marker]}
            if include_future and bucket == self.scope.source_bucket:
                marker["LastModified"] += timedelta(seconds=1)
                stub.add_response("list_object_versions", page, {**args, "Prefix": "trial/"})
                return
            stub.add_response("list_object_versions", page, {**args, "Prefix": "trial/"})
            if source_only:
                return
        for bucket, version in ((self.scope.source_bucket, "original"), (self.scope.restored_bucket, "copy")):
            stub.add_response("get_object", {"VersionId": version, "Body": StreamingBody(io.BytesIO(b"fixture"), 7)},
                {"Bucket": bucket, "ExpectedBucketOwner": self.owner, "Key": "trial/prompt", "VersionId": version})

    def test_command_verifies_all_tables_and_s3_at_the_same_point(self):
        fake_session = Mock()
        sts = Mock()
        sts.get_caller_identity.return_value = {"Account": self.owner}
        kms = Mock()
        clients = {"sts": sts, "dynamodb": self.ddb, "s3": self.s3, "kms": kms}
        fake_session.client.side_effect = lambda name, **_: clients[name]
        with TemporaryDirectory() as directory, Stubber(self.ddb) as ddb, Stubber(self.s3) as s3:
            self.table_history(ddb)
            self.object_history(s3, source_only=True)
            self.object_history(s3)
            manifest = Path(directory) / "recovery.json"
            manifest.write_text(json.dumps(self.manifest))
            output = io.StringIO()
            with patch.object(command.boto3, "Session", return_value=fake_session), \
                    patch.object(command, "S3RecoveryJournal") as Journal, \
                    patch("sys.argv", ["recovery_store_preflight", str(manifest)]), contextlib.redirect_stdout(output):
                verify = Journal.return_value.read_verified
                verify.return_value = self.versions
                self.assertEqual(command.main(), 0)
                options = dict(attempt_id=self.recovery, plan=self.plan, expected_digest=self.scope.plan_digest,
                               restored_kms_key=self.scope.restored_key_arn, max_steps=10)
                self.assertEqual(verify.call_count, 2)
                verify.assert_called_with(**options)
                Journal.assert_called_once_with(client=self.ddb, kms_client=kms, key_arn=self.scope.mapping_key_arn,
                    table_arn=f"{self.arn}foodtech-deletion-progress-dev")
            self.assertEqual(json.loads(output.getvalue()), {"status": "STORE_PROVENANCE_VERIFIED",
                "restore_at": self.manifest["restore_at"], "dynamodb_tables": 4,
                "s3_object_versions": 1, "s3_delete_markers": 1})
            ddb.assert_no_pending_responses()
            s3.assert_no_pending_responses()

    def test_table_time_mismatch_prevents_s3_reads(self):
        with Stubber(self.ddb) as ddb, Stubber(self.s3):
            self.table_history(ddb, shift_last=True)
            with self.assertRaisesRegex(DynamoRestoreVerificationError, "origin or point"):
                self.scope.verify(dynamodb=self.ddb, s3=self.s3, kms=Mock())

    def test_s3_mapping_cannot_use_version_after_table_cutoff(self):
        with Stubber(self.ddb) as ddb, Stubber(self.s3) as s3:
            self.table_history(ddb)
            self.object_history(s3, include_future=True)
            with patch.object(command, "S3RecoveryJournal") as Journal:
                def read(**options):
                    if s3_recovery_plan_digest(options["plan"], options["restored_kms_key"]) != options["expected_digest"]:
                        raise S3RecoveryJournalConflict("plan mismatch")
                    return self.versions
                Journal.return_value.read_verified.side_effect = read
                with self.assertRaises(S3RecoveryJournalConflict):
                    self.scope.verify(dynamodb=self.ddb, s3=self.s3, kms=Mock())

    def test_manual_map_and_invalid_journal_scope_fail_before_aws(self):
        for edits in ({"versions": []}, {"max_steps": True}, {"max_steps": 10001},
                      {"journal_attempt_id": "latest"}, {"replay_plan_digest": "x" * 64},
                      {"restored_key_arn": self.scope.mapping_key_arn}):
            with self.subTest(edits=edits), self.assertRaises(ValueError):
                command.RecoveryStoreSet.from_manifest({**self.manifest, "s3": {**self.manifest["s3"], **edits}})

    def test_history_cap_is_enforced_before_journal_or_destination_reads(self):
        with Stubber(self.ddb) as ddb, Stubber(self.s3) as s3, patch.object(command, "S3RecoveryJournal") as Journal:
            self.table_history(ddb)
            self.object_history(s3, source_only=True)
            bounded = command.RecoveryStoreSet.from_manifest({
                **self.manifest, "s3": {**self.manifest["s3"], "max_steps": 1},
            })
            with self.assertRaisesRegex(S3RestoreVerificationError, "history exceeds"):
                bounded.verify(dynamodb=self.ddb, s3=self.s3, kms=Mock())
            Journal.assert_not_called()
            ddb.assert_no_pending_responses()
            s3.assert_no_pending_responses()

    def test_changed_journal_after_s3_comparison_does_not_return_success(self):
        with Stubber(self.ddb) as ddb, Stubber(self.s3) as s3, patch.object(command, "S3RecoveryJournal") as Journal:
            self.table_history(ddb)
            self.object_history(s3, source_only=True)
            self.object_history(s3)
            Journal.return_value.read_verified.side_effect = [self.versions, self.versions[:1]]
            with self.assertRaisesRegex(S3RecoveryJournalConflict, "changed during verification"):
                self.scope.verify(dynamodb=self.ddb, s3=self.s3, kms=Mock())
            ddb.assert_no_pending_responses()
            s3.assert_no_pending_responses()

    def test_missing_capsule_and_restored_registry_are_rejected_before_aws(self):
        cases = []
        missing = copy.deepcopy(self.manifest)
        del missing["tables"]["link_capsule"]
        cases.append(missing)
        registry = copy.deepcopy(self.manifest)
        registry["tables"]["registry"] = {"source_arn": f"{self.arn}foodtech-deletion-registry-dev",
            "restored_arn": f"{self.arn}foodtech-deletion-registry-restore-{self.recovery}"}
        cases.append(registry)
        duplicate = copy.deepcopy(self.manifest)
        duplicate["tables"]["other"] = duplicate["tables"]["auth"]
        cases.append(duplicate)
        other_attempt = copy.deepcopy(self.manifest)
        other_attempt["tables"]["identity_vault"]["restored_arn"] += "-other"
        cases.append(other_attempt)
        production_bucket = copy.deepcopy(self.manifest)
        production_bucket["s3"]["source_bucket"] = "foodtech-prompts-prod"
        cases.append(production_bucket)
        for manifest in cases:
            with self.subTest(manifest=manifest), self.assertRaises(ValueError):
                command.RecoveryStoreSet.from_manifest(manifest)

    def test_command_rejects_a_session_for_another_account_before_storage_access(self):
        fake_session = Mock()
        fake_session.client.return_value.get_caller_identity.return_value = {"Account": "000000000000"}
        with TemporaryDirectory() as directory:
            manifest = Path(directory) / "recovery.json"
            manifest.write_text(json.dumps(self.manifest))
            with patch.object(command.boto3, "Session", return_value=fake_session), \
                    patch("sys.argv", ["recovery_store_preflight", str(manifest)]), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(command.main(), 1)
        self.assertEqual([call.args for call in fake_session.client.call_args_list], [("sts",)])

    def test_command_rejects_a_different_table_labelled_as_billing_ledger_before_aws(self):
        manifest = copy.deepcopy(self.manifest)
        manifest["tables"]["billing_ledger"] = {
            "source_arn": f"{self.arn}foodtech-test-ledger-dev",
            "restored_arn": f"{self.arn}foodtech-test-ledger-restore-{self.recovery}",
        }
        with TemporaryDirectory() as directory:
            path = Path(directory) / "recovery.json"
            path.write_text(json.dumps(manifest))
            with patch.object(command.boto3, "Session") as session, \
                    patch("sys.argv", ["recovery_store_preflight", str(path)]), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(command.main(), 1)
            session.assert_not_called()

    def test_duplicate_manifest_field_cannot_be_overwritten_before_store_validation(self):
        source = json.dumps(self.manifest["tables"]["billing_ledger"]["source_arn"])
        contents = json.dumps(self.manifest)
        self.assertEqual(contents.count(f'"source_arn": {source}'), 1)
        contents = contents.replace(f'"source_arn": {source}',
                                    f'"source_arn": "unexpected-table", "source_arn": {source}')
        with TemporaryDirectory() as directory:
            path = Path(directory) / "recovery.json"
            path.write_text(contents)
            with patch.object(command.boto3, "Session") as session, \
                    patch("sys.argv", ["recovery_store_preflight", str(path)]), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(command.main(), 1)
            session.assert_not_called()
