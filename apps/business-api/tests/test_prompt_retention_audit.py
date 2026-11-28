import unittest
from datetime import datetime, timedelta, timezone

import boto3
from botocore.stub import Stubber

from foodtech_business_api.prompt_retention_audit import audit
from foodtech_business_api.s3_restore_verification import S3RestoreVerificationError


class PromptRetentionAuditTests(unittest.TestCase):
    def setUp(self):
        self.owner = "123456789012"
        self.prefix = "trial/"
        self.observed = datetime(2026, 11, 29, tzinfo=timezone.utc)
        self.scope = {"Bucket": f"foodtech-prompts-{self.owner}-dev", "ExpectedBucketOwner": self.owner}
        self.request = {**self.scope, "Prefix": self.prefix}
        self.client = boto3.client("s3", region_name="ap-southeast-2",
                                   aws_access_key_id="synthetic", aws_secret_access_key="synthetic")

    def row(self, name, version, age, latest):
        return {"Key": self.prefix + name, "VersionId": version,
                "LastModified": self.observed - timedelta(days=age), "IsLatest": latest}

    def read(self):
        return audit(self.client, owner=self.owner, prefix=self.prefix, observed_at=self.observed)

    def enable(self, stub):
        stub.add_response("get_bucket_versioning", {"Status": "Enabled"}, self.scope)

    def test_counts_hard_expiry_and_older_versions_across_pages(self):
        with Stubber(self.client) as stub:
            self.enable(stub)
            stub.add_response("list_object_versions", {
                "IsTruncated": True, "NextKeyMarker": "trial/b", "NextVersionIdMarker": "latest",
                "Versions": [self.row("a", "ancient", 90, True), self.row("b", "latest", 7, True)],
            }, self.request)
            stub.add_response("list_object_versions", {
                "IsTruncated": False,
                "Versions": [self.row("b", "old", 9, False), self.row("c", "recent", 3, True),
                             self.row("c", "overdue-by-age", 91, False)],
                "DeleteMarkers": [self.row("d", "orphan", 3, True)],
            }, {**self.request, "KeyMarker": "trial/b", "VersionIdMarker": "latest"})
            self.assertEqual(self.read(), {
                "object_versions": 5, "delete_markers": 1, "expired_current_objects": 1,
                "expired_noncurrent_objects": 2, "expired_noncurrent_markers": 0,
                "expired_delete_markers": 1, "unresolved_noncurrent_age": 0,
            })
            stub.assert_no_pending_responses()

    def test_recent_successor_does_not_clear_possible_earlier_expiration(self):
        with Stubber(self.client) as stub:
            self.enable(stub)
            stub.add_response("list_object_versions", {"IsTruncated": False, "Versions": [
                self.row("p", "one", 8, False), self.row("p", "two", 8, False),
            ], "DeleteMarkers": [self.row("p", "latest", 2, True)]}, self.request)
            result = self.read()
            self.assertEqual(result["unresolved_noncurrent_age"], 2)
            self.assertEqual(result["expired_delete_markers"], 0)
            self.assertEqual(result["expired_noncurrent_objects"], 0)

    def test_incomplete_duplicate_and_missing_current_inventory_is_rejected(self):
        pages = (
            {"IsTruncated": True, "Versions": []},
            {"IsTruncated": False, "Versions": [self.row("p", "one", 1, True)] * 2},
            {"IsTruncated": False, "Versions": [self.row("p", "one", 1, False)]},
        )
        for page in pages:
            with self.subTest(page=page), Stubber(self.client) as stub:
                self.enable(stub)
                stub.add_response("list_object_versions", page, self.request)
                with self.assertRaises((ValueError, S3RestoreVerificationError)):
                    self.read()
