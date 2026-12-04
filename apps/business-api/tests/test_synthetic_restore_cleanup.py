from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import unittest

from foodtech_business_api.s3_restore_verification import S3RecoveryPlan, S3RecoveryStep, S3RecoveryVersionMapping
from foodtech_business_api.synthetic_restore_cleanup import (
    SyntheticRestoreCleanupError, cleanup_cdk_inventory, execute_cleanup, freeze_cleanup_receipts, plan_cleanup,
    plan_cleanup_from_evidence, verified_cleanup_digest,
)
from foodtech_business_api.synthetic_restore_fixture import AFTER_S3_CONTENT, PREFIX, REGION, fixture_buckets


ACCOUNT = "123456789012"
RUN = "11111111-1111-4111-8111-111111111111"
ATTEMPT = "11111111-1111-4111-8111-111111111112"
PLAN_DIGEST = "a" * 64
SOURCE, RESTORED = fixture_buckets(RUN)
REPLACED, DELETED = PREFIX + "replaced.txt", PREFIX + "deleted.txt"


def receipt(key, version_id, delete_marker=False):
    return {"key": key, "version_id": version_id, "delete_marker": delete_marker}


def example():
    return {"schema": 1, "region": REGION, "account": ACCOUNT, "run": RUN,
            "source_bucket": SOURCE, "restored_bucket": RESTORED,
            "source_receipts": [receipt(REPLACED, "source-r1"), receipt(REPLACED, "source-r2"),
                                receipt(REPLACED, "source-r3"), receipt(DELETED, "source-d1"),
                                receipt(DELETED, "source-d2", True)],
            "restored_receipts": [receipt(REPLACED, "restored-r1"), receipt(REPLACED, "restored-r2"),
                                  receipt(DELETED, "restored-d1"), receipt(DELETED, "restored-d2", True)]}


class FakeBucketService:
    """No boto client, connections, credentials or AWS writes are used by these tests."""

    def __init__(self, manifest):
        self.rows = {SOURCE: deepcopy(manifest["source_receipts"]), RESTORED: deepcopy(manifest["restored_receipts"])}
        self.calls = []
        self.deletions = []
        self.region = REGION
        self.versioning = "Enabled"
        self.list_overrides = {}
        self.after_delete = lambda: None
        self.policies = {name: self.policy_for(name, receipts) for name, receipts in self.rows.items()}
        self.lifecycle = set()
        self.replication = set()

    @staticmethod
    def policy_for(bucket, rows):
        root = f"arn:aws:s3:::{bucket}/"
        role = f"arn:aws:iam::{ACCOUNT}:role/foodtech-synrestore-{RUN}-clean"
        def policy(sid, key, actions, condition=None):
            return {"Sid": sid, "Effect": "Deny", "Principal": {"AWS": "*"}, "Resource": root + key,
                    "Action": actions, **({"Condition": condition} if condition else {})}
        purge = "s3:DeleteObjectVersion"
        statements = [policy("OnlyReviewedCleanupRoleDeletesVersions", "*", purge, {"ArnNotEquals": {"aws:PrincipalArn": role}})]
        for sid, key in (("PinReplacedVersions", REPLACED), ("PinDeletedVersions", DELETED),
                         ("DenyUnreviewedVersionIds", "*")):
            ids = [row["version_id"] for row in rows if key in ("*", row["key"])]
            statements.append(policy(sid, key, purge, {"StringNotEquals": {"s3:versionid": ids}}))
        if bucket == SOURCE:
            statements.append(policy("SyntheticObjectWritesRequireReviewedSeeder", "*", ["s3:PutObject", "s3:DeleteObject"]))
        else:
            statements.append(policy("RestrictReplayWrites", "*", ["s3:PutObject", "s3:DeleteObject", "s3:PutObjectTagging"]))
        block = policy("KeepVersioningAndRetentionStable", "", ["s3:PutBucketVersioning",
            "s3:PutLifecycleConfiguration", "s3:PutReplicationConfiguration"])
        block["Resource"] = root[:-1]
        return {"Statement": [*statements, block]}

    @staticmethod
    def _absent(code):
        class Absent(ValueError):
            response = {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": 404}}
        raise Absent(code)

    def get_bucket_lifecycle_configuration(self, *, Bucket, ExpectedBucketOwner):
        if Bucket in self.lifecycle:
            return {"Rules": []}
        self._absent("NoSuchLifecycleConfiguration")

    def get_bucket_replication(self, *, Bucket, ExpectedBucketOwner):
        if Bucket in self.replication:
            return {"ReplicationConfiguration": {"Rules": []}}
        self._absent("ReplicationConfigurationNotFoundError")

    def get_bucket_policy(self, *, Bucket, ExpectedBucketOwner):
        self.calls.append(("policy", Bucket, ExpectedBucketOwner))
        return {"Policy": json.dumps(self.policies[Bucket])}

    def get_bucket_location(self, *, Bucket, ExpectedBucketOwner):
        self.calls.append(("location", Bucket, ExpectedBucketOwner))
        if ExpectedBucketOwner != ACCOUNT:
            raise PermissionError("wrong owner")
        return {"LocationConstraint": self.region}

    def get_bucket_versioning(self, *, Bucket, ExpectedBucketOwner):
        self.calls.append(("versioning", Bucket, ExpectedBucketOwner))
        return {"Status": self.versioning}

    def list_object_versions(self, *, Bucket, ExpectedBucketOwner, MaxKeys):
        assert ExpectedBucketOwner == ACCOUNT
        self.calls.append(("all-versions", Bucket, ExpectedBucketOwner, MaxKeys))
        def items(marker):
            return [{"Key": row["key"], "VersionId": row["version_id"],
                     **{key: row[key] for key in ("LastModified", "IsLatest") if key in row}}
                    for row in self.rows[Bucket] if row["delete_marker"] is marker]
        return {"Name": Bucket, "IsTruncated": False, "Versions": items(False), "DeleteMarkers": items(True),
                **self.list_overrides}

    def delete_object(self, *, Bucket, Key, VersionId, ExpectedBucketOwner):
        self.calls.append(("delete-version", Bucket, ExpectedBucketOwner, Key, VersionId))
        matches = [row for row in self.rows[Bucket] if row["key"] == Key and row["version_id"] == VersionId]
        if len(matches) != 1:
            raise AssertionError("delete must name exactly one existing version")
        self.rows[Bucket].remove(matches[0])
        self.deletions.append((Bucket, Key, VersionId))
        self.after_delete()
        return {"VersionId": VersionId, "DeleteMarker": matches[0]["delete_marker"]}


class SyntheticRestoreCleanupTests(unittest.TestCase):
    def setUp(self):
        self.manifest = example()
        self.client = FakeBucketService(self.manifest)

    def test_plan_is_read_only_and_digest_ignores_receipt_order(self):
        plan = plan_cleanup(self.client, self.manifest)
        self.assertFalse(plan.already_empty)
        self.assertEqual(len(plan.pending), 9)
        self.assertEqual(self.client.deletions, [])
        self.assertEqual([call for call in self.client.calls if call[0] == "all-versions"],
                         [("all-versions", SOURCE, ACCOUNT, 10), ("all-versions", RESTORED, ACCOUNT, 10)])
        self.manifest["source_receipts"].reverse()
        self.client.rows[RESTORED].reverse()
        self.assertEqual(plan_cleanup(self.client, self.manifest), plan)

    def test_execute_checks_exact_versions_and_is_idempotent_only_after_full_cleanup(self):
        plan = plan_cleanup(self.client, self.manifest)
        self.assertEqual(execute_cleanup(self.client, self.manifest, approved_digest=plan.digest), 9)
        self.assertEqual(self.client.deletions, [(r.bucket, r.key, r.version_id) for r in plan.pending])
        self.assertTrue(all(row.delete_marker for row in plan.pending[-2:]))
        self.assertEqual(self.client.rows, {SOURCE: [], RESTORED: []})
        self.assertTrue(plan_cleanup(self.client, self.manifest).already_empty)
        self.assertEqual(execute_cleanup(self.client, self.manifest, approved_digest=plan.digest), 0)
        self.assertEqual(len(self.client.deletions), 9)

    def test_cleanup_context_is_bound_to_the_reviewed_manifest(self):
        plan = plan_cleanup(self.client, self.manifest)
        self.assertEqual(freeze_cleanup_receipts(self.manifest), plan.digest)
        context = cleanup_cdk_inventory(self.manifest, approved_digest=plan.digest)
        for bucket, key in ((SOURCE, "source_receipts"), (RESTORED, "restored_receipts")):
            self.assertCountEqual(context[bucket], self.manifest[key])

    def evidence(self):
        point = datetime(2026, 12, 4, 1, 1, tzinfo=timezone.utc)
        before = [row for row in self.manifest["source_receipts"] if row["version_id"] != "source-r3"]
        plan = S3RecoveryPlan(SOURCE, RESTORED, ACCOUNT, PREFIX, point,
                              tuple(S3RecoveryStep(row["key"], row["version_id"], row["delete_marker"]) for row in before))
        mapping = tuple(S3RecoveryVersionMapping(row["key"], row["version_id"], row["version_id"].replace("source", "restored"))
                        for row in before)
        for index, row in enumerate(self.client.rows[SOURCE]):
            after = row["version_id"] == "source-r3"
            row["LastModified"] = point + timedelta(seconds=1 if after else index - 6)
            row["IsLatest"] = after or row["delete_marker"]
        self.after_body = AFTER_S3_CONTENT

        def head(*, Bucket, ExpectedBucketOwner, Key, VersionId):
            self.assertEqual((Bucket, ExpectedBucketOwner, Key, VersionId), (SOURCE, ACCOUNT, REPLACED, "source-r3"))
            return {"VersionId": VersionId, "ContentLength": len(self.after_body)}

        def read(**args):
            from types import SimpleNamespace
            return {**head(**args), "Body": SimpleNamespace(iter_chunks=lambda **_: iter((self.after_body,)), close=lambda: None)}

        self.client.head_object, self.client.get_object = head, read
        return plan, mapping

    def verifier_digest(self, plan, mapping):
        return verified_cleanup_digest(self.client, run=RUN, plan=plan, mappings=mapping,
                                       attempt_id=ATTEMPT, plan_digest=PLAN_DIGEST)

    def test_verified_digest_round_trips_using_frozen_source_receipts_and_full_listings(self):
        plan, mapping = self.evidence()
        actual = self.verifier_digest(plan, mapping)
        self.assertNotEqual(actual, freeze_cleanup_receipts(self.manifest))
        self.assertEqual([call for call in self.client.calls if call[0] == "all-versions"],
                         [("all-versions", SOURCE, ACCOUNT, 10), ("all-versions", RESTORED, ACCOUNT, 10)])
        recovered = plan_cleanup_from_evidence(self.client, account=ACCOUNT, run=RUN,
            source_receipts=list(reversed(self.manifest["source_receipts"])), verified_digest=actual,
            attempt_id=ATTEMPT, plan_digest=PLAN_DIGEST, restore_at=plan.restore_at)
        approved = freeze_cleanup_receipts(self.manifest)
        self.assertEqual(freeze_cleanup_receipts(recovered), approved)
        self.assertEqual(set(cleanup_cdk_inventory(recovered, approved_digest=approved)), {SOURCE, RESTORED})
        self.assertFalse(self.client.deletions)

    def test_full_inventory_rejects_extra_key_and_unmapped_destination(self):
        plan, mapping = self.evidence()
        for bucket in (SOURCE, RESTORED):
            self.client.rows[bucket].append(receipt("outside-historical-prefix.txt", "external-v"))
            with self.subTest(bucket=bucket), self.assertRaisesRegex(SyntheticRestoreCleanupError, "unexpected key"):
                self.verifier_digest(plan, mapping)
            self.client.rows[bucket].pop()
        self.client.rows[RESTORED][0]["version_id"] = "restored-unmapped"
        with self.assertRaisesRegex(SyntheticRestoreCleanupError, "whole source or target"):
            self.verifier_digest(plan, mapping)

    def test_post_cutoff_source_must_match_concrete_fixture_and_time(self):
        plan, mapping = self.evidence()
        self.after_body = b"X" * len(AFTER_S3_CONTENT)
        with self.assertRaisesRegex(SyntheticRestoreCleanupError, "post-cutoff bytes"):
            self.verifier_digest(plan, mapping)
        self.after_body = AFTER_S3_CONTENT
        row = next(row for row in self.client.rows[SOURCE] if row["version_id"] == "source-r3")
        row["LastModified"] = plan.restore_at
        with self.assertRaisesRegex(SyntheticRestoreCleanupError, "post-cutoff version"):
            self.verifier_digest(plan, mapping)

    def test_reconstruction_cannot_adopt_same_shape_changed_source_or_destination(self):
        plan, mapping = self.evidence()
        digest = self.verifier_digest(plan, mapping)
        args = {"account": ACCOUNT, "run": RUN, "verified_digest": digest,
                "attempt_id": ATTEMPT, "plan_digest": PLAN_DIGEST, "restore_at": plan.restore_at,
                "source_receipts": self.manifest["source_receipts"]}
        for bucket in (SOURCE, RESTORED):
            row = self.client.rows[bucket][0]
            before = row["version_id"]
            row["version_id"] = "different-v"
            with self.subTest(bucket=bucket), self.assertRaises(SyntheticRestoreCleanupError):
                plan_cleanup_from_evidence(self.client, **args)
            row["version_id"] = before
        forged = deepcopy(self.manifest["source_receipts"])
        forged[0]["version_id"] = "unreviewed-seed"
        with self.assertRaises(SyntheticRestoreCleanupError):
            plan_cleanup_from_evidence(self.client, **{**args, "source_receipts": forged})
        for key, value in (("attempt_id", RUN), ("plan_digest", "b" * 64),
                           ("restore_at", plan.restore_at + timedelta(seconds=1)),
                           ("verified_digest", freeze_cleanup_receipts(self.manifest))):
            with self.subTest(evidence_field=key), self.assertRaisesRegex(SyntheticRestoreCleanupError, "bound verifier"):
                plan_cleanup_from_evidence(self.client, **{**args, key: value})
        self.assertFalse(self.client.deletions)

    def test_either_stack_not_yet_closed_stops_before_first_delete(self):
        digest = plan_cleanup(self.client, self.manifest).digest
        for bucket in (SOURCE, RESTORED):
            with self.subTest(bucket=bucket):
                policy = self.client.policies[bucket]
                locked = policy["Statement"].pop(0)
                with self.assertRaisesRegex(SyntheticRestoreCleanupError, "both exact cleanup policies"):
                    execute_cleanup(self.client, self.manifest, approved_digest=digest)
                policy["Statement"].insert(0, locked)
        self.assertEqual(self.client.deletions, [])

    def test_existing_lifecycle_or_replication_stops_before_first_delete(self):
        digest = plan_cleanup(self.client, self.manifest).digest
        for drift in (self.client.lifecycle, self.client.replication):
            drift.add(RESTORED)
            with self.assertRaisesRegex(SyntheticRestoreCleanupError, "lifecycle and replication"):
                execute_cleanup(self.client, self.manifest, approved_digest=digest)
            drift.clear()
        self.assertFalse(self.client.deletions)

    def test_changed_digest_or_receipt_stops_before_any_lookup(self):
        digest = plan_cleanup(self.client, self.manifest).digest
        self.client.calls.clear()
        other = deepcopy(self.manifest)
        other["source_receipts"][0]["version_id"] = "unapproved"
        for manifest, approval in ((self.manifest, None), (self.manifest, "0" * 64), (other, digest)):
            with self.subTest(approval=approval), self.assertRaisesRegex(SyntheticRestoreCleanupError, "approval"):
                execute_cleanup(self.client, manifest, approved_digest=approval)
        self.assertEqual(self.client.calls, [])

    def test_missing_incomplete_or_duplicate_receipts_are_not_approved_even_if_empty(self):
        self.client.rows = {SOURCE: [], RESTORED: []}
        for bad in ([], self.manifest["source_receipts"][:-1], [receipt(REPLACED, "duplicate")] * 5):
            self.manifest["source_receipts"] = bad
            with self.subTest(bad=bad), self.assertRaises(SyntheticRestoreCleanupError):
                plan_cleanup(self.client, self.manifest)
        self.assertEqual(self.client.calls, [])

    def test_partial_or_replaced_live_inventory_stops_before_first_delete(self):
        digest = plan_cleanup(self.client, self.manifest).digest
        for modify in (lambda rows: rows.pop(), lambda rows: rows.clear(),
                       lambda rows: rows.__setitem__(0, receipt(REPLACED, "foreign"))):
            self.client.rows[RESTORED] = deepcopy(self.manifest["restored_receipts"])
            modify(self.client.rows[RESTORED])
            with self.assertRaisesRegex(SyntheticRestoreCleanupError, "complete verified"):
                execute_cleanup(self.client, self.manifest, approved_digest=digest)
        self.assertEqual(self.client.deletions, [])

    def test_foreign_paths_truncated_and_prefiltered_inventory_are_rejected(self):
        for overrides in ({"IsTruncated": True}, {"Prefix": PREFIX}, {"Delimiter": "/"}, {"Name": "other-bucket"},
                          {"CommonPrefixes": [{"Prefix": "elsewhere/"}]}, {"NextKeyMarker": "another-page"}):
            self.client.list_overrides = overrides
            with self.subTest(overrides=overrides), self.assertRaisesRegex(SyntheticRestoreCleanupError, "unfiltered"):
                plan_cleanup(self.client, self.manifest)
        self.client.list_overrides = {}
        for path in ("foreign.txt", PREFIX + "unexpected.txt"):
            self.client.rows[SOURCE].append(receipt(path, "foreign"))
            with self.assertRaises(SyntheticRestoreCleanupError):
                plan_cleanup(self.client, self.manifest)
            self.client.rows[SOURCE].pop()
        self.assertEqual(self.client.deletions, [])

    def test_invalid_region_owner_namespace_and_versioning_fail_before_deletes(self):
        self.client.region = "us-east-1"
        with self.assertRaisesRegex(SyntheticRestoreCleanupError, "region"):
            plan_cleanup(self.client, self.manifest)
        self.client.region = REGION
        self.client.versioning = "Suspended"
        with self.assertRaisesRegex(SyntheticRestoreCleanupError, "versioning"):
            plan_cleanup(self.client, self.manifest)
        self.client.versioning = "Enabled"
        with self.assertRaises(PermissionError):
            plan_cleanup(self.client, {**self.manifest, "account": "000000000000"})
        self.client.calls.clear()
        with self.assertRaisesRegex(SyntheticRestoreCleanupError, "exact synthetic run"):
            plan_cleanup(self.client, {**self.manifest, "restored_bucket": SOURCE})
        self.assertEqual(self.client.calls, [])

    def test_interrupt_or_external_mutation_does_not_resume_partial_cleanup(self):
        digest = plan_cleanup(self.client, self.manifest).digest
        def mutate():
            self.client.rows[SOURCE].append(receipt(REPLACED, "intervening-write"))
        self.client.after_delete = mutate
        with self.assertRaisesRegex(SyntheticRestoreCleanupError, "stop without retrying"):
            execute_cleanup(self.client, self.manifest, approved_digest=digest)
        self.assertEqual(len(self.client.deletions), 1)
        self.client.rows[SOURCE].pop()
        with self.assertRaisesRegex(SyntheticRestoreCleanupError, "complete verified"):
            execute_cleanup(self.client, self.manifest, approved_digest=digest)
        self.assertEqual(len(self.client.deletions), 1)

    def test_ambiguous_delete_failure_does_not_repeat_a_request(self):
        digest = plan_cleanup(self.client, self.manifest).digest
        def interrupt():
            raise TimeoutError("no response after possible delete")
        self.client.after_delete = interrupt
        with self.assertRaises(TimeoutError):
            execute_cleanup(self.client, self.manifest, approved_digest=digest)
        self.assertEqual(len(self.client.deletions), 1)
