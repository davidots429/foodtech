import unittest
from io import BytesIO
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import boto3
from botocore.response import StreamingBody
from botocore.stub import Stubber

from foodtech_business_api.s3_restore_verification import (
    RestoredS3Version, S3RecoveryVersionMapping, S3RestoreInventory, S3RestoreVerificationError,
    S3RecoveryStep, plan_s3_recovery, verify_s3_recovery_point, verify_s3_restored_versions,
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
