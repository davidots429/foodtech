"""Persist an exact prompt deletion plan before applying it under a writer fence."""

import json
from datetime import datetime, timezone

from .dynamodb_restore_verification import aware_timestamp
from .prompt_object_ownership import OwnedPromptPurgePlan, PromptOwnerScope
from .prompt_object_purge import PromptObjectPurgePlan, prompt_object_key
from .prompt_retention_audit import PromptVersion

_DOMAIN = "PROMPT_PURGE"
_MAX_CHECKPOINT_BYTES = 16384


def _encode_plan(plan, purpose):
    objects = plan.objects
    version_rows = sorted(objects.observed, key=lambda row: (row.key, row.version))
    checkpoint = json.dumps({
        "schema": 1,
        "account": objects.owner,
        "purpose": purpose,
        "max_objects": objects.max_objects,
        "max_versions": objects.max_versions,
        "owners": [(object_id, scope.epoch, scope.pseudonym_digest) for object_id, scope in plan.owners],
        "versions": [(row.key, row.version, row.modified_at.astimezone(timezone.utc).isoformat(), row.marker, row.latest)
                     for row in version_rows],
    }, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("ascii")
    if len(checkpoint) > _MAX_CHECKPOINT_BYTES:
        raise ValueError("prompt purge plan exceeds the encrypted checkpoint limit")
    return checkpoint


def _decode_plan(checkpoint, *, account, purpose, max_objects, max_versions):
    try:
        if not isinstance(checkpoint, bytes) or not 1 <= len(checkpoint) <= _MAX_CHECKPOINT_BYTES:
            raise ValueError
        data = json.loads(checkpoint)
        if (not isinstance(data, dict) or type(data["schema"]) is not int or data["schema"] != 1
                or data["account"] != account or data["purpose"] != purpose
                or type(data["max_objects"]) is not int or not 1 <= data["max_objects"] <= max_objects
                or type(data["max_versions"]) is not int or not 1 <= data["max_versions"] <= max_versions
                or not isinstance(data["owners"], list) or len(data["owners"]) > data["max_objects"]
                or not isinstance(data["versions"], list) or len(data["versions"]) > data["max_versions"]):
            raise ValueError
        owners, keys = [], set()
        for object_id, epoch, digest in data["owners"]:
            key = prompt_object_key(object_id)
            scope = PromptOwnerScope(purpose, epoch, digest)
            scope.partition(purpose)
            if key in keys:
                raise ValueError
            owners.append((object_id, scope))
            keys.add(key)
        if owners != sorted(owners, key=lambda row: row[0]):
            raise ValueError
        observed, identifiers = set(), set()
        for key, version, timestamp, marker, latest in data["versions"]:
            stamp = datetime.fromisoformat(timestamp)
            if (key not in keys or not isinstance(version, str) or not version or version == "null"
                    or not aware_timestamp(stamp) or type(marker) is not bool or type(latest) is not bool
                    or (key, version) in identifiers):
                raise ValueError
            observed.add(PromptVersion(key, version, stamp, marker, latest))
            identifiers.add((key, version))
        objects = PromptObjectPurgePlan(account, tuple(object_id for object_id, _ in owners),
                                        data["max_objects"], data["max_versions"], frozenset(observed))
        plan = OwnedPromptPurgePlan(objects, tuple(owners))
        if _encode_plan(plan, purpose) != checkpoint:
            raise ValueError
        return plan
    except (AttributeError, KeyError, TypeError, ValueError, UnicodeError, OverflowError, RecursionError):
        raise ValueError("invalid prompt purge checkpoint") from None


class PromptPurgeRecovery:
    """Resume the prompt domain using an authenticated, encrypted checkpoint.

    The scheduled worker supplies a context manager that holds its deletion
    authorization and excludes in-flight prompt writers for this request.
    Only trusted, locked Capsule inventory may supply the initial scopes.
    """

    def __init__(self, *, ownership, s3, progress, cipher, hold_writer_fence, capsule_plan,
                 max_pages: int, max_objects: int, max_versions: int):
        if (not callable(hold_writer_fence) or capsule_plan.progress_store is not progress
                or cipher.source_table_arn != ownership.table or ownership.purpose not in capsule_plan.approved_purposes
                or any(type(limit) is not int or limit <= 0 for limit in (max_pages, max_objects, max_versions))):
            raise ValueError("bounded, guarded prompt purge dependencies required")
        self.ownership, self.s3, self.progress, self.cipher = ownership, s3, progress, cipher
        self.hold_writer_fence, self.capsule_plan = hold_writer_fence, capsule_plan
        self.max_pages, self.max_objects, self.max_versions = max_pages, max_objects, max_versions

    def run(self, *, subject: str, request_id: str) -> dict:
        scope = {"subject": subject, "request_id": request_id}
        progress_scope = {**scope, "domain": _DOMAIN, "cipher": self.cipher}
        with self.hold_writer_fence(**scope):
            saved = self.progress.load_checkpoint(**progress_scope)
            if saved is None:
                scopes = []

                def collect(entry):
                    if entry.purpose == self.ownership.purpose:
                        if len(scopes) >= self.max_pages:
                            raise ValueError("prompt ownership page limit exceeded")
                        scopes.append(PromptOwnerScope(entry.purpose, entry.epoch, entry.pseudonym_digest))

                self.capsule_plan.use_prepared(authenticated_subject=subject, request_id=request_id, action=collect)
                plan = self.ownership.prepare_purge(
                    self.s3, scopes=tuple(scopes), max_pages=self.max_pages,
                    max_objects=self.max_objects, max_versions=self.max_versions,
                )
                checkpoint = _encode_plan(plan, self.ownership.purpose)
                self.progress.save_checkpoint(**progress_scope, expected_version=0,
                                              state="IN_PROGRESS", checkpoint=checkpoint)
                version = 1
            else:
                version = saved["version"]
                if type(version) is not int or (version, saved["state"]) not in {
                    (1, "IN_PROGRESS"), (2, "VERIFYING"),
                }:
                    raise ValueError("invalid prompt purge progress state")
                checkpoint = saved["checkpoint"]
                plan = _decode_plan(checkpoint, account=self.ownership.account, purpose=self.ownership.purpose,
                                    max_objects=self.max_objects, max_versions=self.max_versions)

            versions = self.ownership.purge(self.s3, plan)
            if version == 1:
                self.progress.save_checkpoint(**progress_scope, expected_version=1,
                                              state="VERIFYING", checkpoint=checkpoint)
            return {"state": "VERIFYING", "objects": len(plan.owners), "versions": versions}
