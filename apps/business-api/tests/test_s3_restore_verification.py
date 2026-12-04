import unittest
from io import BytesIO
from dataclasses import replace
from unittest.mock import Mock
from datetime import datetime, timedelta, timezone

import boto3
from botocore.config import Config
from botocore.response import StreamingBody
from botocore.stub import Stubber

from foodtech_business_api.s3_recovery_replay import replay_s3_recovery
from foodtech_business_api.s3_restore_verification import (
    RestoredS3Version, S3RecoveryVersionMapping, S3RestoreInventory, S3RestoreVerificationError,
    S3RecoveryStep, _version_digest, plan_s3_recovery, verify_s3_recovery_point, verify_s3_restored_versions,
)


class S3RestoreVerificationTests(unittest.TestCase):
    def setUp(self):
        self.client = boto3.client("s3", region_name="ap-southeast-2",
                                   aws_access_key_id="synthetic", aws_secret_access_key="synthetic")
        self.buckets = {"source_bucket": "foodtech-prompts-dev",
                        "restored_bucket": "foodtech-prompts-restore-dev", "expected_owner": "123456789012"}
        self.bucket = {"Bucket": self.buckets["restored_bucket"], "ExpectedBucketOwner": self.buckets["expected_owner"]}
        self.scope = {**self.bucket, "Prefix": "account/"}
        self.key = "account/object"
        self.versions = (RestoredS3Version(self.key, "old", False, False),
                         RestoredS3Version(self.key, "tomb", True, True))
        stamp = datetime(2026, 11, 28, tzinfo=timezone.utc)
        self.old = {"Key": self.key, "VersionId": "old", "IsLatest": False, "LastModified": stamp}
        self.marker = {"Key": self.key, "VersionId": "tomb", "IsLatest": True, "LastModified": stamp}

    def verify(self, expected):
        return verify_s3_restored_versions(self.client, prefix=self.scope["Prefix"], expected=expected, **self.buckets)

    def enable(self, stub):
        stub.add_response("get_bucket_versioning", {"Status": "Enabled"}, self.bucket)

    def test_aggregate_object_budget_stops_before_second_get(self):
        first = {"Bucket": self.buckets["source_bucket"], "ExpectedBucketOwner": self.buckets["expected_owner"],
                 "Key": self.key, "VersionId": "version"}
        second = {**first, "Bucket": self.buckets["restored_bucket"], "VersionId": "copy"}
        content = b"four"
        remaining = [7]
        with Stubber(self.client) as stub:
            stub.add_response("head_object", {"VersionId": "version", "ContentLength": 4}, first)
            stub.add_response("get_object", {"VersionId": "version", "ContentLength": 4,
                "Body": StreamingBody(BytesIO(content), 4)}, first)
            stub.add_response("head_object", {"VersionId": "copy", "ContentLength": 4}, second)
            _version_digest(self.client, first["Bucket"], first["ExpectedBucketOwner"], self.key, "version", remaining)
            self.assertEqual(remaining, [3])
            with self.assertRaisesRegex(S3RestoreVerificationError, "byte bound exceeded"):
                _version_digest(self.client, second["Bucket"], second["ExpectedBucketOwner"], self.key, "copy", remaining)
            stub.assert_no_pending_responses()

    def test_object_size_drift_is_rejected_and_body_is_closed(self):
        params = {**self.bucket, "Key": self.key, "VersionId": "old"}
        raw = BytesIO(b"content")
        with Stubber(self.client) as stub:
            stub.add_response("head_object", {"VersionId": "old", "ContentLength": 6}, params)
            stub.add_response("get_object", {"VersionId": "old", "ContentLength": 7,
                "Body": StreamingBody(raw, 7)}, params)
            with self.assertRaisesRegex(S3RestoreVerificationError, "differs"):
                _version_digest(self.client, params["Bucket"], params["ExpectedBucketOwner"], self.key, "old", [10])
            self.assertTrue(raw.closed)
            stub.assert_no_pending_responses()

    def test_source_byte_fixture_digest_is_checked_even_when_restore_matches(self):
        from hashlib import sha256
        s3 = Mock()
        plan = self.plan_fixture_without_historical_markers()
        with unittest.mock.patch("foodtech_business_api.s3_restore_verification._source_history_at", return_value={
                self.key: [(self.old["LastModified"], "old", False, True)]
            }), unittest.mock.patch("foodtech_business_api.s3_restore_verification.verify_s3_restored_versions",
                                   return_value=S3RestoreInventory(1, 0)), \
                unittest.mock.patch("foodtech_business_api.s3_restore_verification._version_digest",
                                   return_value=sha256(b"foreign content").digest()) as digests:
            with self.assertRaisesRegex(S3RestoreVerificationError, "source bytes differ"):
                verify_s3_recovery_point(s3, **self.buckets, prefix=self.scope["Prefix"], restore_at=self.old["LastModified"],
                    versions=(S3RecoveryVersionMapping(self.key, "old", "restored-old"),), plan=plan,
                    expected_source_digests={(self.key, "old"): sha256(b"expected fixture").digest()})
        self.assertEqual(digests.call_count, 1)

    def plan_fixture_without_historical_markers(self):
        from foodtech_business_api.s3_restore_verification import S3RecoveryPlan
        return S3RecoveryPlan(self.buckets["source_bucket"], self.buckets["restored_bucket"],
            self.buckets["expected_owner"], self.scope["Prefix"], self.old["LastModified"],
            (S3RecoveryStep(self.key, "old", False),))

    def test_exact_object_versions_and_delete_markers_across_both_markers(self):
        with Stubber(self.client) as stub:
            self.enable(stub)
            stub.add_response("list_object_versions", {"IsTruncated": True, "NextKeyMarker": self.key,
                "NextVersionIdMarker": "tomb", "DeleteMarkers": [self.marker]}, self.scope)
            stub.add_response("list_object_versions", {"IsTruncated": False, "Versions": [self.old]},
                              {**self.scope, "KeyMarker": self.key, "VersionIdMarker": "tomb"})
            self.assertEqual(self.verify(self.versions), S3RestoreInventory(1, 1))
            stub.assert_no_pending_responses()

    def test_missing_wrong_current_extra_or_duplicate_version_fails(self):
        for changes in ({"DeleteMarkers": []},
                        {"DeleteMarkers": [{**self.marker, "IsLatest": False}]},
                        {"Versions": [self.old, self.old]},
                        {"Versions": [self.old, {**self.old, "VersionId": "foreign"}]}):
            with self.subTest(changes=changes), Stubber(self.client) as stub:
                self.enable(stub)
                page = {"IsTruncated": False, "Versions": [self.old], "DeleteMarkers": [self.marker]}
                stub.add_response("list_object_versions", {**page, **changes}, self.scope)
                with self.assertRaises(S3RestoreVerificationError):
                    self.verify(self.versions)
                stub.assert_no_pending_responses()

    def test_empty_scope_requires_terminal_page_and_enabled_versioning(self):
        with Stubber(self.client) as stub:
            self.enable(stub)
            stub.add_response("list_object_versions", {"IsTruncated": False}, self.scope)
            self.assertEqual(self.verify(()), S3RestoreInventory(0, 0))
            stub.add_response("get_bucket_versioning", {"Status": "Suspended"}, self.bucket)
            with self.assertRaises(S3RestoreVerificationError):
                self.verify(())
            self.enable(stub)
            stub.add_response("list_object_versions", {"IsTruncated": True}, self.scope)
            with self.assertRaises(S3RestoreVerificationError):
                self.verify(())
            stub.assert_no_pending_responses()

    def test_unscoped_duplicate_or_missing_latest_manifest_rejected_before_aws(self):
        with Stubber(self.client) as stub:
            for manifest in ((self.versions[0],), self.versions * 2,
                             (RestoredS3Version("account-other/object", "old", False, True),),
                             (RestoredS3Version(self.key, "null", False, True),)):
                with self.subTest(manifest=manifest), self.assertRaises(ValueError):
                    self.verify(manifest)
            stub.assert_no_pending_responses()


    def recovery_inputs(self):
        self.restore_at = self.old["LastModified"] + timedelta(seconds=1)
        self.source = {**self.bucket, "Bucket": self.buckets["source_bucket"]}
        self.future = {**self.old, "VersionId": "future", "IsLatest": True,
                       "LastModified": self.restore_at + timedelta(seconds=1)}
        self.source_marker = {**self.marker, "LastModified": self.restore_at, "IsLatest": False}
        return (S3RecoveryVersionMapping(self.key, "old", "restored-old"),
                S3RecoveryVersionMapping(self.key, "tomb", "restored-tomb"))

    def verify_point(self, versions, *, plan=None):
        return verify_s3_recovery_point(self.client, prefix=self.scope["Prefix"], restore_at=self.restore_at,
                                        versions=versions, plan=plan, **self.buckets)

    def plan(self):
        return plan_s3_recovery(self.client, prefix=self.scope["Prefix"], restore_at=self.restore_at,
                               **self.buckets)

    def source_history(self, stub, marker=None):
        stub.add_response("get_bucket_versioning", {"Status": "Enabled"}, self.source)
        stub.add_response("list_object_versions", {"IsTruncated": False,
            "Versions": [self.future, self.old], "DeleteMarkers": [marker or self.source_marker]},
            {**self.source, "Prefix": self.scope["Prefix"]})

    def restored_history(self, stub):
        self.enable(stub)
        stub.add_response("list_object_versions", {"IsTruncated": False,
            "Versions": [{**self.old, "VersionId": "restored-old"}],
            "DeleteMarkers": [{**self.marker, "VersionId": "restored-tomb"}]}, self.scope)

    def object_version(self, stub, bucket, version, value, response_version=None):
        stream = BytesIO(value)
        stub.add_response("get_object", {"Body": StreamingBody(stream, len(value)),
            "VersionId": response_version or version}, {**bucket, "Key": self.key, "VersionId": version})
        return stream

    def test_recovery_point_checks_versions_marker_at_exact_cutoff_and_object_bytes(self):
        plan = self.recovery_inputs()
        with Stubber(self.client) as stub:
            self.source_history(stub)
            self.restored_history(stub)
            source = self.object_version(stub, self.source, "old", b"test version")
            target = self.object_version(stub, self.bucket, "restored-old", b"test version")
            self.assertEqual(self.verify_point(plan), S3RestoreInventory(1, 1))
            self.assertTrue(source.closed and target.closed)
            stub.assert_no_pending_responses()

    def test_matching_version_ids_do_not_hide_content_mismatch(self):
        plan = self.recovery_inputs()
        with Stubber(self.client) as stub:
            self.source_history(stub)
            self.restored_history(stub)
            source = self.object_version(stub, self.source, "old", b"left")
            target = self.object_version(stub, self.bucket, "restored-old", b"rght")
            with self.assertRaisesRegex(S3RestoreVerificationError, "bytes differ"):
                self.verify_point(plan)
            self.assertTrue(source.closed and target.closed)
            stub.assert_no_pending_responses()

    def test_wrong_version_response_closes_body_and_stops(self):
        plan = self.recovery_inputs()
        with Stubber(self.client) as stub:
            self.source_history(stub)
            self.restored_history(stub)
            source = self.object_version(stub, self.source, "old", b"value", response_version="other")
            with self.assertRaisesRegex(S3RestoreVerificationError, "unexpected S3 object version"):
                self.verify_point(plan)
            self.assertTrue(source.closed)
            stub.assert_no_pending_responses()

    def test_future_or_missing_source_version_is_rejected_before_destination_lookup(self):
        plan = self.recovery_inputs()
        for mapping in (plan[:1], plan + (S3RecoveryVersionMapping(self.key, "future", "restored-future"),)):
            with self.subTest(mapping=mapping), Stubber(self.client) as stub:
                self.source_history(stub)
                with self.assertRaisesRegex(S3RestoreVerificationError, "differs from source versions"):
                    self.verify_point(mapping)
                stub.assert_no_pending_responses()

    def test_ambiguous_historical_latest_or_missing_time_stops_before_destination_lookup(self):
        plan = self.recovery_inputs()
        invalid = (self.source_marker | {"LastModified": self.old["LastModified"]},
                   {name: value for name, value in self.source_marker.items() if name != "LastModified"})
        for marker in invalid:
            with self.subTest(marker=marker), Stubber(self.client) as stub:
                self.source_history(stub, marker=marker)
                with self.assertRaises(S3RestoreVerificationError):
                    self.verify_point(plan)
                stub.assert_no_pending_responses()

    def test_non_bijective_mapping_is_rejected_before_listing(self):
        plan = self.recovery_inputs()
        second = S3RecoveryVersionMapping(self.key, "tomb", "restored-old")
        with Stubber(self.client) as stub:
            with self.assertRaisesRegex(ValueError, "ambiguous S3 recovery version mapping"):
                self.verify_point((plan[0], second))
            stub.assert_no_pending_responses()


    def test_build_and_verify_plan_including_marker_as_last_step(self):
        mapping = self.recovery_inputs()
        with Stubber(self.client) as stub:
            self.source_history(stub)
            plan = self.plan()
            self.assertEqual(plan.steps, (S3RecoveryStep(self.key, "old", False),
                                          S3RecoveryStep(self.key, "tomb", True)))
            self.assertNotIn(self.key, repr(plan))
            self.assertNotIn(self.key, repr(plan.steps))
            self.source_history(stub)
            self.restored_history(stub)
            self.object_version(stub, self.source, "old", b"payload")
            self.object_version(stub, self.bucket, "restored-old", b"payload")
            self.assertEqual(self.verify_point(mapping, plan=plan), S3RestoreInventory(1, 1))
            stub.assert_no_pending_responses()

    def test_recovery_plan_checks_scope_and_fresh_source_order(self):
        mapping = self.recovery_inputs()
        with Stubber(self.client) as stub:
            self.source_history(stub)
            plan = self.plan()
            with self.assertRaisesRegex(ValueError, "outside the expected scope"):
                self.verify_point(mapping, plan=replace(plan, prefix="unrelated/"))
            self.source_history(stub)
            with self.assertRaisesRegex(S3RestoreVerificationError, "no longer matches"):
                self.verify_point(mapping, plan=replace(plan, steps=plan.steps[::-1]))
            stub.assert_no_pending_responses()

    def test_plan_rejects_unordered_history_even_if_current_at_cutoff_can_be_determined(self):
        self.recovery_inputs()
        old_tomb = {**self.marker, "VersionId": "older-tomb", "IsLatest": False,
                    "LastModified": self.old["LastModified"]}
        with Stubber(self.client) as stub:
            stub.add_response("get_bucket_versioning", {"Status": "Enabled"}, self.source)
            stub.add_response("list_object_versions", {"IsTruncated": False,
                "Versions": [self.future, self.old], "DeleteMarkers": [self.source_marker, old_tomb]},
                {**self.source, "Prefix": self.scope["Prefix"]})
            with self.assertRaisesRegex(S3RestoreVerificationError, "replay order is ambiguous"):
                self.plan()
            stub.assert_no_pending_responses()


    def replay_inputs(self):
        self.recovery_inputs()
        self.client = boto3.client("s3", region_name="ap-southeast-2",
            aws_access_key_id="synthetic", aws_secret_access_key="synthetic",
            config=Config(retries={"total_max_attempts": 1, "mode": "standard"}))
        self.kms = "arn:aws:kms:ap-southeast-2:123456789012:key/restored"
        self.claim, self.record = Mock(), Mock()

    def replay_preflight(self, stub, *, nonempty=False, size=7):
        self.source_history(stub)
        plan = self.plan()
        self.source_history(stub)
        self.enable(stub)
        empty = {"IsTruncated": False}
        stub.add_response("list_object_versions", {**empty, "DeleteMarkers": [self.marker]} if nonempty else empty,
                          self.scope)
        if not nonempty:
            stub.add_response("head_object", {"VersionId": "old", "ContentLength": size},
                              {**self.source, "Key": self.key, "VersionId": "old"})
        return plan

    def replay(self, plan):
        return replay_s3_recovery(self.client, plan=plan, restored_kms_key=self.kms,
                                 claim_destination=self.claim, record_mapping=self.record)

    def copy_response(self, stub, **changes):
        payload = {"CopyObjectResult": {"ETag": "example"}, "VersionId": "restored-old",
                   "ServerSideEncryption": "aws:kms", "SSEKMSKeyId": self.kms}
        stub.add_response("copy_object", {**payload, **changes}, {
            **self.bucket, "Key": self.key, "ExpectedSourceBucketOwner": self.buckets["expected_owner"],
            "CopySource": {"Bucket": self.buckets["source_bucket"], "Key": self.key, "VersionId": "old"},
            "ServerSideEncryption": "aws:kms", "SSEKMSKeyId": self.kms,
        })

    def test_replay_records_copy_and_marker_before_final_byte_verification(self):
        self.replay_inputs()
        with Stubber(self.client) as stub:
            plan = self.replay_preflight(stub)
            self.copy_response(stub)
            stub.add_response("delete_object", {"DeleteMarker": True, "VersionId": "restored-tomb"},
                              {**self.bucket, "Key": self.key})
            self.source_history(stub)
            self.restored_history(stub)
            self.object_version(stub, self.source, "old", b"content")
            self.object_version(stub, self.bucket, "restored-old", b"content")
            self.assertEqual(self.replay(plan), S3RestoreInventory(1, 1))
            stub.assert_no_pending_responses()
        self.claim.assert_called_once_with(plan)
        self.assertEqual([call.args[0] for call in self.record.call_args_list], [
            S3RecoveryVersionMapping(self.key, "old", "restored-old"),
            S3RecoveryVersionMapping(self.key, "tomb", "restored-tomb"),
        ])

    def test_partial_destination_oversize_or_ambiguous_write_stops(self):
        for case in ("nonempty", "size", "result", "journal"):
            with self.subTest(case=case):
                self.replay_inputs()
                with Stubber(self.client) as stub:
                    plan = self.replay_preflight(stub, nonempty=case == "nonempty",
                                                  size=5 * 1024**3 + 1 if case == "size" else 7)
                    if case in ("result", "journal"):
                        self.copy_response(stub, **({"VersionId": "null"} if case == "result" else {}))
                    if case == "journal":
                        self.record.side_effect = RuntimeError("synthetic sink timeout")
                    with self.assertRaises(RuntimeError if case == "journal" else S3RestoreVerificationError):
                        self.replay(plan)
                    stub.assert_no_pending_responses()
                self.assertEqual(self.record.call_count, 1 if case == "journal" else 0)

    def test_client_with_retry_enabled_is_rejected_before_source_or_destination_reads(self):
        self.recovery_inputs()
        with Stubber(self.client) as stub:
            self.source_history(stub)
            plan = self.plan()
            with self.assertRaisesRegex(ValueError, "automatic retries disabled"):
                replay_s3_recovery(self.client, plan=plan, restored_kms_key="arn:aws:kms:ap-southeast-2:123456789012:key/restored",
                                   claim_destination=Mock(), record_mapping=Mock())
            stub.assert_no_pending_responses()
