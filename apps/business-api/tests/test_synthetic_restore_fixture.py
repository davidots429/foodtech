import unittest
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

from foodtech_business_api import recovery_store_preflight as preflight
from foodtech_business_api.s3_recovery_journal import S3RecoveryJournal, s3_recovery_plan_digest
from foodtech_business_api.s3_recovery_replay import replay_s3_recovery
from foodtech_business_api.s3_restore_verification import (
    S3RecoveryPlan, S3RecoveryStep, S3RestoreInventory, S3RestoreVerificationError,
)
from foodtech_business_api.synthetic_restore_fixture import (
    AFTER_S3_CONTENT, PREFIX, PURPOSES, fixture_buckets, fixture_item, fixture_put_request, fixture_s3_digests,
    fixture_s3_seed_requests, fixture_tables, verify_fixture_tables,
)


class SyntheticRestoreFixtureTests(unittest.TestCase):
    account = "123456789012"
    run_id = "27366414-9ec5-4339-9bcc-94f58745f0cc"

    def setUp(self):
        self.buckets = fixture_buckets(self.run_id)
        self.tables = fixture_tables(self.account, self.run_id)
        self.stamp = datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)
        self.plan = S3RecoveryPlan(*self.buckets, self.account, PREFIX, self.stamp, (
            S3RecoveryStep(PREFIX + "deleted.txt", "d0", False),
            S3RecoveryStep(PREFIX + "deleted.txt", "d1", True),
            S3RecoveryStep(PREFIX + "replaced.txt", "r0", False),
            S3RecoveryStep(PREFIX + "replaced.txt", "r1", False),
        ))
        base = f"arn:aws:kms:ap-southeast-2:{self.account}:key/"
        self.manifest = {"account": self.account, "recovery_id": self.run_id,
            "restore_at": self.stamp.isoformat().replace("+00:00", "Z"), "tables": deepcopy(self.tables),
            "synthetic_fixture": True, "s3": {"source_bucket": self.buckets[0], "restored_bucket": self.buckets[1],
                "prefix": PREFIX, "journal_attempt_id": self.run_id,
                "restored_key_arn": base + self.run_id,
                "mapping_key_arn": base + "27366414-9ec5-4339-9bcc-94f58745f0cd",
                "replay_plan_digest": s3_recovery_plan_digest(self.plan, base + self.run_id), "max_steps": 10}}

    def scan_rows(self, *, TableName, ConsistentRead, Limit):
        self.assertTrue(ConsistentRead)
        for purpose, binding in self.tables.items():
            for field, phases in (("source_arn", ("AFTER", "BEFORE")), ("restored_arn", ("BEFORE",))):
                if binding[field] == TableName:
                    self.assertEqual(Limit, len(phases) + 1)
                    items = [fixture_item(self.run_id, purpose, phase) for phase in phases]
                    return {"Count": len(items), "ScannedCount": len(items), "Items": items}
        self.fail("unreviewed table")

    def test_seed_request_only_targets_one_literal_marker_in_a_synthetic_source(self):
        pk = {"S": f"FIXTURE#{self.run_id}"}
        for purpose in PURPOSES:
            for phase in ("BEFORE", "AFTER"):
                request = fixture_put_request(self.account, self.run_id, purpose, phase)
                self.assertEqual(request["TableName"], self.tables[purpose]["source_arn"])
                self.assertEqual(request["Item"], {"pk": pk, "sk": {"S": phase},
                    "provenance": {"S": "SYNTHETIC"}, "marker": {"S": f"{purpose}:{phase.lower()}"}})
                self.assertEqual(request["ConditionExpression"], "attribute_not_exists(pk)")
        with self.assertRaises(ValueError):
            fixture_put_request(self.account, self.run_id, "other-table", "BEFORE")

    def test_s3_seed_preserves_literal_ownership_encryption_and_marker_boundaries(self):
        key = self.manifest["s3"]["restored_key_arn"]
        before = fixture_s3_seed_requests(self.account, self.run_id, key, "BEFORE")
        after = fixture_s3_seed_requests(self.account, self.run_id, key, "AFTER")
        self.assertEqual([method for method, _ in before + after],
                         ["put_object", "put_object", "put_object", "delete_object", "put_object"])
        self.assertEqual([args["Key"] for _, args in before + after],
                         [PREFIX + name for name in ("replaced.txt", "replaced.txt", "deleted.txt", "deleted.txt", "replaced.txt")])
        for method, args in before + after:
            self.assertEqual((args["Bucket"], args["ExpectedBucketOwner"]), (self.buckets[0], self.account))
            if method == "put_object":
                self.assertEqual((args["ServerSideEncryption"], args["SSEKMSKeyId"]), ("aws:kms", key))
            else:
                self.assertNotIn("VersionId", args)
        with self.assertRaisesRegex(ValueError, "source storage key"):
            fixture_s3_seed_requests(self.account, self.run_id, key.replace("ap-southeast-2", "us-east-1"), "BEFORE")

    def test_verified_fixture_label_and_exact_reads_are_distinct(self):
        mock = Mock()
        mock.scan.side_effect = self.scan_rows
        scope = preflight.RecoveryStoreSet.from_manifest(self.manifest)
        client = object()
        with patch.object(preflight, "verify_restored_table") as table, \
                patch.object(preflight, "plan_s3_recovery", return_value=self.plan), \
                patch.object(preflight, "S3RecoveryJournal") as journal, \
                patch.object(preflight, "verify_s3_recovery_point", return_value=S3RestoreInventory(3, 1)) as s3, \
                patch.object(preflight, "verified_cleanup_digest", return_value="a" * 64) as bridge:
            result = scope.verify(dynamodb=mock, s3=client, kms=object(), max_object_bytes=10000)
        self.assertEqual(result, {"status": "SYNTHETIC_STORE_PROVENANCE_VERIFIED", "restore_at": self.manifest["restore_at"],
            "dynamodb_tables": 3, "s3_object_versions": 3, "s3_delete_markers": 1, "synthetic_cleanup_evidence_sha256": "a" * 64})
        self.assertEqual(table.call_count, 3)
        self.assertEqual(mock.scan.call_count, 6)
        self.assertEqual(journal.return_value.read_verified.call_count, 2)
        expected_journal = f"arn:aws:dynamodb:ap-southeast-2:{self.account}:table/foodtech-synrestore-{self.run_id}-journal"
        self.assertEqual(journal.call_args.kwargs["table_arn"], expected_journal)
        self.assertEqual(s3.call_args.kwargs["max_object_bytes"], 1024 - len(AFTER_S3_CONTENT))
        self.assertEqual(s3.call_args.kwargs["expected_source_digests"], fixture_s3_digests(self.plan))
        bridge.assert_called_once_with(client, run=self.run_id, plan=self.plan,
            mappings=journal.return_value.read_verified.return_value, attempt_id=scope.attempt_id, plan_digest=scope.plan_digest)

    def test_shared_or_other_run_journal_fails_before_aws(self):
        client, s3 = Mock(), Mock()
        options = dict(plan=self.plan, attempt_id=self.run_id,
                       restored_kms_key=self.manifest["s3"]["restored_key_arn"])
        for name in ("foodtech-deletion-progress-dev",
                     "foodtech-synrestore-11111111-1111-1111-1111-111111111111-journal"):
            journal = S3RecoveryJournal(client=client,
                table_arn=f"arn:aws:dynamodb:ap-southeast-2:{self.account}:table/{name}",
                key_arn=self.manifest["s3"]["mapping_key_arn"], kms_client=Mock(), providers=Mock(), sdk=Mock())
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, "same storage scope"):
                    journal.replay(s3, **options)
                with self.assertRaisesRegex(ValueError, "same storage scope"):
                    journal.read_verified(**options, expected_digest=self.manifest["s3"]["replay_plan_digest"],
                                          max_steps=10)
        self.assertFalse(client.mock_calls or s3.mock_calls)

    def test_s3_only_checks_journal_and_contents_but_never_restores_or_claims_release(self):
        scope = preflight.RecoveryStoreSet.from_manifest(self.manifest)
        client, s3, kms = Mock(), Mock(), Mock()
        with patch.object(preflight, "verify_restored_table") as tables, \
                patch.object(preflight, "plan_s3_recovery", return_value=self.plan), \
                patch.object(preflight, "S3RecoveryJournal") as journal, \
                patch.object(preflight, "verify_s3_recovery_point", return_value=S3RestoreInventory(3, 1)) as body, \
                patch.object(preflight, "verified_cleanup_digest", return_value="d" * 64):
            result = scope.verify_synthetic_s3_leg(dynamodb=client, s3=s3, kms=kms, max_object_bytes=4096)
            journal.return_value.read_verified.side_effect = [(), ("changed",)]
            with self.assertRaises(preflight.S3RecoveryJournalConflict):
                scope.verify_synthetic_s3_leg(dynamodb=client, s3=s3, kms=kms, max_object_bytes=4096)
        self.assertEqual(result, {
            "status": "SYNTHETIC_S3_LEG_VERIFIED", "run": self.run_id, "attempt": self.run_id,
            "plan_digest": self.manifest["s3"]["replay_plan_digest"], "restore_at": self.manifest["restore_at"],
            "s3_object_versions": 3, "s3_delete_markers": 1, "s3_inventory_sha256": "d" * 64,
            "dynamodb_restore_verified": False, "deletion_authorized": False, "release_authorized": False,
        })
        self.assertEqual(body.call_args.kwargs["expected_source_digests"], fixture_s3_digests(self.plan))
        tables.assert_not_called()
        client.scan.assert_not_called()

    def test_s3_only_rejects_ordinary_scope_and_excess_history_before_reads(self):
        from dataclasses import replace

        scope = preflight.RecoveryStoreSet.from_manifest(self.manifest)
        client = Mock()
        for invalid in (replace(scope, fixture_id=None), replace(scope, max_steps=4), replace(scope, max_steps=11)):
            with self.assertRaisesRegex(ValueError, "bounded synthetic"):
                invalid.verify_synthetic_s3_leg(dynamodb=client, s3=client, kms=client, max_object_bytes=1024)
        self.assertFalse(client.mock_calls)

    def test_mixed_canonical_and_synthetic_bindings_fail(self):
        edits = [
            ("implicit", lambda m: m.pop("synthetic_fixture")),
            ("false", lambda m: m.update(synthetic_fixture=False)),
            ("canonical-table", lambda m: m["tables"]["identity_vault"].update(
                source_arn=f"arn:aws:dynamodb:ap-southeast-2:{self.account}:table/foodtech-identity-vault-dev")),
            ("another-table", lambda m: m["tables"]["link_capsule"].update(restored_arn="other")),
            ("extra-purpose", lambda m: m["tables"].update(auth=m["tables"]["link_capsule"])),
            ("different-bucket", lambda m: m["s3"].update(source_bucket="foodtech-prompts-dev")),
            ("different-prefix", lambda m: m["s3"].update(prefix="other/")),
        ]
        for case, edit in edits:
            with self.subTest(case=case):
                manifest = deepcopy(self.manifest)
                edit(manifest)
                with self.assertRaises(ValueError):
                    preflight.RecoveryStoreSet.from_manifest(manifest)

    def test_foreign_rows_duplicate_after_marker_and_pagination_are_rejected(self):
        def validate(change):
            def scan(**params):
                result = self.scan_rows(**params)
                return change(result) if params["TableName"].endswith("-dst") else result
            client = Mock()
            client.scan.side_effect = scan
            with self.assertRaisesRegex(ValueError, "inventory differs"):
                verify_fixture_tables(client, self.account, self.run_id)
        validate(lambda r: {**r, "LastEvaluatedKey": {"pk": {"S": "continued"}}})
        validate(lambda r: {**r, "Items": r["Items"] * 2, "Count": 2, "ScannedCount": 2})
        validate(lambda r: {**r, "ScannedCount": 2})
        validate(lambda r: {**r, "Items": [{**r["Items"][0], "provenance": {"S": "ACTUAL"}}]})
        validate(lambda r: {**r, "Items": [{**r["Items"][0], "sk": {"S": "AFTER"}}]})
        validate(lambda r: {**r, "Items": [{**r["Items"][0], "unexpected": {"S": "not a fixture"}}]})

    def test_fixture_replay_stops_before_destination_or_journal_on_wrong_source_bytes(self):
        s3 = Mock()
        s3.meta.config.retries = {"total_max_attempts": 1}
        claim, record = Mock(), Mock()
        with patch("foodtech_business_api.s3_recovery_replay._version_digest", return_value=b"wrong"):
            with self.assertRaisesRegex(S3RestoreVerificationError, "source bytes differ"):
                replay_s3_recovery(s3, plan=self.plan, restored_kms_key=self.manifest["s3"]["restored_key_arn"],
                                   claim_destination=claim, record_mapping=record)
        claim.assert_not_called()
        record.assert_not_called()
        s3.copy_object.assert_not_called()

    def test_unreviewed_s3_shape_is_rejected(self):
        for rows in (self.plan.steps[:-1], (*reversed(self.plan.steps),), (
                *self.plan.steps[:3], S3RecoveryStep(PREFIX + "other.txt", "x", False))):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                fixture_s3_digests(SimpleNamespace(steps=rows))
