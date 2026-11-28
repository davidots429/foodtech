import json
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import Mock
from uuid import uuid4

from foodtech_business_api.deletion_progress import DeletionProgressConflict
from foodtech_business_api.prompt_object_ownership import OwnedPromptPurgePlan, PromptOwnerScope
from foodtech_business_api.prompt_object_purge import PromptObjectPurgePlan, prompt_object_key
from foodtech_business_api.prompt_purge_recovery import PromptPurgeRecovery
from foodtech_business_api.prompt_retention_audit import PromptVersion


class PromptPurgeRecoveryTests(unittest.TestCase):
    def setUp(self):
        account, purpose = "123456789012", "PROMPT"
        object_id = str(uuid4())
        owner = PromptOwnerScope(purpose, "2026-11", "A" * 43)
        self.owner = owner
        version = PromptVersion(prompt_object_key(object_id), "version-1",
                                datetime(2026, 11, 28, tzinfo=timezone.utc), False, True)
        objects = PromptObjectPurgePlan(account, (object_id,), 5, 20, frozenset({version}))
        self.plan = OwnedPromptPurgePlan(objects, ((object_id, owner),))
        self.ownership = Mock(account=account, purpose=purpose, table="synthetic-prompt-table")
        self.ownership.prepare_purge.return_value = self.plan
        self.ownership.purge.side_effect = self.purge
        self.progress = Mock()
        self.progress.load_checkpoint.side_effect = lambda **_: self.saved
        self.progress.save_checkpoint.side_effect = self.save
        self.s3, self.cipher = Mock(), Mock(source_table_arn=self.ownership.table)
        self.capsule_plan = Mock(progress_store=self.progress, approved_purposes=frozenset({"PROMPT", "OTHER"}))
        self.capsule_plan.use_prepared.side_effect = self.visit_capsule
        self.saved, self.fence_held = None, False
        self.scope = {"subject": "synthetic-subject", "request_id": str(uuid4())}
        self.worker = PromptPurgeRecovery(
            ownership=self.ownership, s3=self.s3, progress=self.progress, cipher=self.cipher,
            hold_writer_fence=self.fence, capsule_plan=self.capsule_plan,
            max_pages=3, max_objects=5, max_versions=20,
        )

    @contextmanager
    def fence(self, **scope):
        self.assertEqual(scope, self.scope)
        self.fence_held = True
        try:
            yield
        finally:
            self.fence_held = False

    def save(self, *, expected_version, state, checkpoint, **scope):
        self.assertTrue(self.fence_held)
        self.assertEqual(scope, {**self.scope, "domain": "PROMPT_PURGE", "cipher": self.cipher})
        self.assertEqual(expected_version, 0 if self.saved is None else self.saved["version"])
        self.saved = {"version": expected_version + 1, "state": state, "checkpoint": checkpoint}

    def visit_capsule(self, *, authenticated_subject, request_id, action):
        self.assertTrue(self.fence_held)
        self.assertEqual((authenticated_subject, request_id), (self.scope["subject"], self.scope["request_id"]))
        action(PromptOwnerScope("OTHER", self.owner.epoch, self.owner.pseudonym_digest))
        action(self.owner)

    def purge(self, s3, plan):
        self.assertTrue(self.fence_held)
        self.assertIs(s3, self.s3)
        self.assertGreater(self.saved["version"], 0)
        self.assertEqual(plan, self.plan)
        return 1

    def test_retry_uses_original_encrypted_checkpoint_without_rebuilding_inventory(self):
        self.ownership.purge.side_effect = TimeoutError("synthetic interruption")
        with self.assertRaises(TimeoutError):
            self.worker.run(**self.scope)
        self.assertFalse(self.fence_held)
        self.assertEqual(self.saved["state"], "IN_PROGRESS")
        checkpoint = self.saved["checkpoint"]
        self.ownership.purge.side_effect = self.purge
        expected = {"state": "VERIFYING", "objects": 1, "versions": 1}
        self.assertEqual(self.worker.run(**self.scope), expected)
        self.assertEqual(self.worker.run(**self.scope), expected)
        self.assertEqual(self.saved, {"state": "VERIFYING", "version": 2, "checkpoint": checkpoint})
        self.assertEqual(self.progress.save_checkpoint.call_count, 2)
        self.capsule_plan.use_prepared.assert_called_once()
        self.ownership.prepare_purge.assert_called_once_with(
            self.s3, scopes=(self.owner,), max_pages=3, max_objects=5, max_versions=20)

    def test_conflicting_initial_save_never_applies_candidate(self):
        self.progress.save_checkpoint.side_effect = DeletionProgressConflict
        with self.assertRaises(DeletionProgressConflict):
            self.worker.run(**self.scope)
        self.ownership.purge.assert_not_called()

    def test_modified_or_wrong_account_checkpoint_fails_before_deletion(self):
        self.worker.run(**self.scope)
        self.ownership.purge.reset_mock()
        original = json.loads(self.saved["checkpoint"])
        for changed in (original | {"account": "000000000000"},
                        original | {"versions": original["versions"] * 2},
                        original | {"scope_override": True}):
            self.saved["checkpoint"] = json.dumps(changed, separators=(",", ":"), sort_keys=True).encode("ascii")
            with self.assertRaisesRegex(ValueError, "invalid prompt purge checkpoint"):
                self.worker.run(**self.scope)
        self.ownership.purge.assert_not_called()
        self.ownership.prepare_purge.assert_called_once()

    def test_checkpoint_overflow_stops_before_any_purge(self):
        oversized = PromptVersion(next(iter(self.plan.objects.observed)).key, "X" * 16900,
                                  datetime(2026, 11, 28, tzinfo=timezone.utc), False, True)
        objects = self.plan.objects
        self.ownership.prepare_purge.return_value = OwnedPromptPurgePlan(
            PromptObjectPurgePlan(objects.owner, objects.object_ids, 5, 20, frozenset({oversized})),
            self.plan.owners,
        )
        with self.assertRaisesRegex(ValueError, "encrypted checkpoint limit"):
            self.worker.run(**self.scope)
        self.progress.save_checkpoint.assert_not_called()
        self.ownership.purge.assert_not_called()

    def test_unavailable_verified_capsule_fails_before_purge_or_checkpoint_creation(self):
        self.capsule_plan.use_prepared.side_effect = ValueError("synthetic missing Capsule page")
        with self.assertRaisesRegex(ValueError, "Capsule page"):
            self.worker.run(**self.scope)
        self.ownership.prepare_purge.assert_not_called()
        self.ownership.purge.assert_not_called()
        self.progress.save_checkpoint.assert_not_called()
