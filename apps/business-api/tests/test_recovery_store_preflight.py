import contextlib
import copy
import io
import json
import unittest
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import boto3
from botocore.response import StreamingBody
from botocore.stub import Stubber

from foodtech_business_api import recovery_store_preflight as command
from foodtech_business_api.dynamodb_restore_verification import DynamoRestoreVerificationError
from foodtech_business_api.s3_restore_verification import S3RestoreVerificationError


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
                   "prefix": "trial/", "versions": [
                       {"key": "trial/prompt", "source_version_id": "original", "restored_version_id": "copy"},
                       {"key": "trial/prompt", "source_version_id": "marker", "restored_version_id": "marker-copy"},
                   ]},
        }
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

    def object_history(self, stub, *, include_future=False):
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
        for bucket, version in ((self.scope.source_bucket, "original"), (self.scope.restored_bucket, "copy")):
            stub.add_response("get_object", {"VersionId": version, "Body": StreamingBody(io.BytesIO(b"fixture"), 7)},
                {"Bucket": bucket, "ExpectedBucketOwner": self.owner, "Key": "trial/prompt", "VersionId": version})

    def test_command_verifies_all_tables_and_s3_at_the_same_point(self):
        fake_session = Mock()
        sts = Mock()
        sts.get_caller_identity.return_value = {"Account": self.owner}
        clients = {"sts": sts, "dynamodb": self.ddb, "s3": self.s3}
        fake_session.client.side_effect = lambda name, **_: clients[name]
        with TemporaryDirectory() as directory, Stubber(self.ddb) as ddb, Stubber(self.s3) as s3:
            self.table_history(ddb)
            self.object_history(s3)
            manifest = Path(directory) / "recovery.json"
            manifest.write_text(json.dumps(self.manifest))
            output = io.StringIO()
            with patch.object(command.boto3, "Session", return_value=fake_session), \
                    patch("sys.argv", ["recovery_store_preflight", str(manifest)]), contextlib.redirect_stdout(output):
                self.assertEqual(command.main(), 0)
            self.assertEqual(json.loads(output.getvalue()), {"status": "STORE_PROVENANCE_VERIFIED",
                "restore_at": self.manifest["restore_at"], "dynamodb_tables": 4,
                "s3_object_versions": 1, "s3_delete_markers": 1})
            ddb.assert_no_pending_responses()
            s3.assert_no_pending_responses()

    def test_table_time_mismatch_prevents_s3_reads(self):
        with Stubber(self.ddb) as ddb, Stubber(self.s3):
            self.table_history(ddb, shift_last=True)
            with self.assertRaisesRegex(DynamoRestoreVerificationError, "origin or point"):
                self.scope.verify(dynamodb=self.ddb, s3=self.s3)

    def test_s3_mapping_cannot_use_version_after_table_cutoff(self):
        with Stubber(self.ddb) as ddb, Stubber(self.s3) as s3:
            self.table_history(ddb)
            self.object_history(s3, include_future=True)
            with self.assertRaisesRegex(S3RestoreVerificationError, "differs from source versions"):
                self.scope.verify(dynamodb=self.ddb, s3=self.s3)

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
