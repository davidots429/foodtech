import unittest
from datetime import datetime, timedelta, timezone

import boto3
from botocore.stub import Stubber

from foodtech_business_api.prompt_retention_sweeper import prepare_sweep, sweep


class PromptRetentionSweeperTests(unittest.TestCase):
    def setUp(self):
        self.owner = "123456789012"
        self.prefix = "trial/"
        self.observed = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=1)
        self.scope = {"Bucket": f"foodtech-prompts-{self.owner}-dev", "ExpectedBucketOwner": self.owner}
        self.s3 = boto3.client("s3", region_name="ap-southeast-2",
                               aws_access_key_id="synthetic", aws_secret_access_key="synthetic")
        self.stub = Stubber(self.s3)
        self.stub.activate()
        self.addCleanup(self.stub.deactivate)
        self.current = self.row("a", "current", 90, True)
        self.history = self.row("a", "history", 95, False)
        self.ambiguous = self.row("b", "ambiguous", 8, False)
        self.recent = self.row("b", "recent", 2, True)

    def row(self, name, version, age, latest):
        return {"Key": self.prefix + name, "VersionId": version,
                "LastModified": self.observed - timedelta(days=age), "IsLatest": latest}

    def inventory(self, versions=(), markers=(), *, prefix=None):
        self.stub.add_response("get_bucket_versioning", {"Status": "Enabled"}, self.scope)
        self.stub.add_response("list_object_versions", {
            "IsTruncated": False, "Versions": list(versions), "DeleteMarkers": list(markers),
        }, {**self.scope, "Prefix": self.prefix if prefix is None else prefix})

    def delete(self, row):
        self.stub.add_response("delete_object", {}, {**self.scope, "Key": row["Key"], "VersionId": row["VersionId"]})

    def freeze(self, max_versions=12, max_deletions=8):
        return prepare_sweep(self.s3, owner=self.owner, prefix=self.prefix, observed_at=self.observed,
                             max_versions=max_versions, max_deletions=max_deletions)

    def test_only_expired_versions_are_deleted_and_history_goes_first(self):
        orphan = self.row("c", "marker", 1, True)
        self.inventory([self.current, self.recent, self.history, self.ambiguous], [orphan])
        plan = self.freeze()
        self.inventory([self.ambiguous, self.history, self.recent, self.current], [orphan])
        self.delete(self.history)
        self.inventory([self.current], prefix="trial/a")
        self.delete(self.current)
        self.inventory(markers=[orphan], prefix="trial/c")
        self.delete(orphan)
        self.inventory([self.ambiguous, self.recent])
        self.assertEqual(sweep(self.s3, plan), 3)
        self.stub.assert_no_pending_responses()

    def test_retry_can_finish_after_an_earlier_target_is_already_absent(self):
        self.inventory([self.current, self.history])
        plan = self.freeze()
        self.inventory([self.current])
        self.inventory([self.current], prefix="trial/a")
        self.delete(self.current)
        self.inventory()
        self.assertEqual(sweep(self.s3, plan), 2)
        self.stub.assert_no_pending_responses()

    def test_superseding_version_invalidates_frozen_plan_before_deletion(self):
        self.inventory([self.current, self.history])
        plan = self.freeze()
        self.inventory([self.row("a", "new", 1, True), {**self.current, "IsLatest": False}, self.history])
        with self.assertRaisesRegex(ValueError, "changed"):
            sweep(self.s3, plan)
        self.stub.assert_no_pending_responses()

    def test_missing_retained_version_invalidates_frozen_plan(self):
        self.inventory([self.recent, self.ambiguous])
        plan = self.freeze()
        self.inventory([self.recent])
        with self.assertRaisesRegex(ValueError, "changed"):
            sweep(self.s3, plan)
        self.stub.assert_no_pending_responses()

    def test_current_version_stays_if_history_still_exists_after_delete_ack(self):
        self.inventory([self.current, self.history])
        plan = self.freeze()
        self.inventory([self.current, self.history])
        self.delete(self.history)
        self.inventory([self.current, self.history], prefix="trial/a")
        with self.assertRaisesRegex(ValueError, "other history"):
            sweep(self.s3, plan)
        self.stub.assert_no_pending_responses()

    def test_sweeper_detects_residual_target_even_when_service_acknowledges_delete(self):
        old = self.row("b", "old", 91, False)
        self.inventory([self.recent, old])
        plan = self.freeze()
        self.inventory([self.recent, old])
        self.delete(old)
        self.inventory([self.recent, old])
        with self.assertRaisesRegex(ValueError, "retained inventory"):
            sweep(self.s3, plan)
        self.stub.assert_no_pending_responses()

    def test_future_cutoff_cannot_make_versions_eligible_prematurely(self):
        with self.assertRaisesRegex(ValueError, "nonfuture"):
            prepare_sweep(self.s3, owner=self.owner, prefix=self.prefix,
                          observed_at=datetime.now(timezone.utc) + timedelta(days=1),
                          max_versions=10, max_deletions=5)
        self.stub.assert_no_pending_responses()

    def test_inventory_and_deletion_bounds_are_enforced_before_write(self):
        self.inventory([self.current, self.history])
        with self.assertRaisesRegex(ValueError, "deletion bound"):
            self.freeze(max_versions=2, max_deletions=1)
        self.inventory([self.current, self.history])
        with self.assertRaisesRegex(ValueError, "observation bound"):
            self.freeze(max_versions=1, max_deletions=1)
        self.stub.assert_no_pending_responses()
