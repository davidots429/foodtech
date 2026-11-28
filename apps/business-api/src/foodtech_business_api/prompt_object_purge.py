"""Purge all versions of explicitly scoped, opaque prompt object keys."""

import re
from dataclasses import dataclass, field
from uuid import UUID

from .dynamodb_restore_verification import aware_timestamp
from .prompt_retention_audit import PromptVersion
from .prompt_retention_sweeper import delete_reviewed_prompt_versions
from .s3_restore_verification import list_s3_versions

_OBJECT_PREFIX = "objects/v1/"


def prompt_object_key(value):
    try:
        parsed = UUID(value)
        if parsed.version != 4 or str(parsed) != value:
            raise ValueError
    except (AttributeError, TypeError, ValueError):
        raise ValueError("reviewed opaque prompt object ID required") from None
    return _OBJECT_PREFIX + value


def _scope(owner, object_ids, max_objects, max_versions):
    if (not isinstance(owner, str) or not re.fullmatch(r"[0-9]{12}", owner)
            or type(max_objects) is not int or type(max_versions) is not int
            or min(max_objects, max_versions) <= 0 or not isinstance(object_ids, tuple)
            or len(object_ids) > max_objects):
        raise ValueError("explicit prompt object scope and work limits required")
    keys = tuple(sorted(prompt_object_key(value) for value in object_ids))
    if len(set(keys)) != len(keys):
        raise ValueError("reviewed prompt object IDs repeat")
    return keys


def _capture(s3, owner, keys, maximum):
    bucket = f"foodtech-prompts-{owner}-dev"
    versions = set()
    for key in keys:
        rows = {}
        for row, marker in list_s3_versions(s3, bucket, owner, key):
            if row["Key"] != key:
                continue
            stamp, version = row.get("LastModified"), row["VersionId"]
            if not aware_timestamp(stamp) or version in rows or version == "null":
                raise ValueError("invalid prompt object version history")
            if len(versions) + len(rows) >= maximum:
                raise ValueError("prompt object history exceeds the approved work limit")
            rows[version] = PromptVersion(key, version, stamp, marker, row["IsLatest"])
        if rows:
            latest = [row for row in rows.values() if row.latest]
            if len(latest) != 1 or latest[0].modified_at != max(row.modified_at for row in rows.values()):
                raise ValueError("current prompt version is missing or inconsistent")
        versions.update(rows.values())
    return frozenset(versions)


@dataclass(frozen=True, repr=False)
class PromptObjectPurgePlan:
    owner: str
    object_ids: tuple[str, ...] = field(repr=False)
    max_objects: int
    max_versions: int
    observed: frozenset[PromptVersion] = field(repr=False)


def prepare_prompt_object_purge(s3, *, owner: str, object_ids: tuple[str, ...],
                                max_objects: int, max_versions: int) -> PromptObjectPurgePlan:
    """Freeze only opaque object IDs from the separately verified ownership inventory."""
    keys = _scope(owner, object_ids, max_objects, max_versions)
    return PromptObjectPurgePlan(owner, object_ids, max_objects, max_versions,
                                 _capture(s3, owner, keys, max_versions))


def purge_prompt_objects(s3, plan: PromptObjectPurgePlan) -> int:
    """Purge the bounded exact scope while the caller holds its mutation fence.

    Returns the number of planned versions verified absent, including prior
    successful attempts. The ownership inventory, not this operation, must
    establish that every intended object ID is represented.
    """
    if not isinstance(plan, PromptObjectPurgePlan):
        raise ValueError("frozen prompt object purge plan required")
    keys = _scope(plan.owner, plan.object_ids, plan.max_objects, plan.max_versions)
    if (not isinstance(plan.observed, frozenset) or len(plan.observed) > plan.max_versions
            or any(not isinstance(row, PromptVersion) or row.key not in keys
                   or not row.version or row.version == "null" for row in plan.observed)):
        raise ValueError("invalid frozen prompt object purge inventory")
    still_present = _capture(s3, plan.owner, keys, plan.max_versions)
    if not still_present <= plan.observed:
        raise ValueError("prompt object versions changed after planning")
    targets = sorted(still_present, key=lambda row: (row.key, row.latest, row.modified_at, row.version))
    delete_reviewed_prompt_versions(s3, owner=plan.owner, targets=targets, observed=still_present)
    if _capture(s3, plan.owner, keys, plan.max_versions):
        raise ValueError("prompt object versions remain after purge")
    return len(plan.observed)
