import unittest
from datetime import datetime, timezone
from uuid import uuid4

import boto3
from botocore.stub import Stubber

from foodtech_business_api.prompt_object_purge import prepare_prompt_object_purge, purge_prompt_objects


class PromptObjectPurgeTests(unittest.TestCase):
    def setUp(self):
        self.owner = "123456789012"
        self.object_id = str(uuid4())
        self.key = "objects/v1/" + self.object_id
        self.bucket = f"foodtech-prompts-{self.owner}-dev"
        self.scope = {"Bucket": self.bucket, "ExpectedBucketOwner": self.owner}
        self.s3 = boto3.client("s3", region_name="ap-southeast-2",
                               aws_access_key_id="synthetic", aws_secret_access_key="synthetic")
        self.stub = Stubber(self.s3)
        self.stub.activate()
        self.addCleanup(self.stub.deactivate)

    def row(self, version, latest, *, key=None):
        return {"Key": key or self.key, "VersionId": version, "IsLatest": latest,
                "LastModified": datetime(2026, 11, 28, 1 if latest else 0, tzinfo=timezone.utc)}

    def page(self, versions=(), markers=()):
        self.stub.add_response("get_bucket_versioning", {"Status": "Enabled"}, self.scope)
        self.stub.add_response("list_object_versions", {
            "IsTruncated": False, "Versions": list(versions), "DeleteMarkers": list(markers),
        }, {**self.scope, "Prefix": self.key})

    def delete(self, version):
        self.stub.add_response("delete_object", {}, {**self.scope, "Key": self.key, "VersionId": version})

    def plan(self, ids=None, max_versions=8):
        return prepare_prompt_object_purge(self.s3, owner=self.owner, object_ids=(self.object_id,) if ids is None else ids,
                                           max_objects=4, max_versions=max_versions)

    def test_purges_fresh_history_and_marker_of_exact_key_only(self):
        previous = self.row("previous", False)
        marker = self.row("marker", True)
        unrelated = self.row("suffix-version", True, key=self.key + "-another-object")
        self.page([previous, unrelated], [marker])
        plan = self.plan()
        self.page([unrelated, previous], [marker])
        self.delete("previous")
        self.page([unrelated], [marker])
        self.delete("marker")
        self.page([unrelated])
        self.assertEqual(purge_prompt_objects(self.s3, plan), 2)
        self.stub.assert_no_pending_responses()

    def test_new_version_invalidates_review_before_any_delete(self):
        original = self.row("original", True)
        self.page([original])
        plan = self.plan()
        self.page([{**original, "IsLatest": False}, self.row("new", True)])
        with self.assertRaisesRegex(ValueError, "changed after planning"):
            purge_prompt_objects(self.s3, plan)
        self.stub.assert_no_pending_responses()

    def test_retry_only_deletes_versions_still_present(self):
        self.page([self.row("history", False), self.row("current", True)])
        plan = self.plan()
        self.page([self.row("current", True)])
        self.page([self.row("current", True)])
        self.delete("current")
        self.page()
        self.assertEqual(purge_prompt_objects(self.s3, plan), 2)
        self.stub.assert_no_pending_responses()

    def test_current_marker_is_not_removed_if_any_prior_version_survives(self):
        history, marker = self.row("history", False), self.row("marker", True)
        self.page([history], [marker])
        plan = self.plan()
        self.page([history], [marker])
        self.delete("history")
        self.page([history], [marker])
        with self.assertRaisesRegex(ValueError, "other history"):
            purge_prompt_objects(self.s3, plan)
        self.stub.assert_no_pending_responses()

    def test_invalid_opaque_id_duplicate_and_excess_versions_fail(self):
        for ids in (("objects/v1/" + self.object_id,), (self.object_id, self.object_id), ("customer@email",)):
            with self.assertRaises(ValueError):
                self.plan(ids)
        self.page([self.row("history", False), self.row("current", True)])
        with self.assertRaisesRegex(ValueError, "work limit"):
            self.plan(max_versions=1)
        self.stub.assert_no_pending_responses()
