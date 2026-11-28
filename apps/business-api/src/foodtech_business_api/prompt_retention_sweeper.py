"""Bounded, explicit-version deletion for provably expired development prompts."""

from dataclasses import dataclass, field
from datetime import datetime, timezone

from .dynamodb_restore_verification import aware_timestamp
from .prompt_retention_audit import PromptVersion, classify_prompt_versions, prompt_inventory
from .s3_restore_verification import list_s3_versions


@dataclass(frozen=True)
class SweepPlan:
    owner: str
    prefix: str = field(repr=False)
    observed_at: datetime
    max_versions: int
    max_deletions: int
    inventory: tuple[PromptVersion, ...] = field(repr=False)


def _bounds(max_versions, max_deletions):
    if (type(max_versions) is not int or type(max_deletions) is not int
            or not 0 < max_deletions <= max_versions):
        raise ValueError("explicit positive observation and deletion limits required")


def _check_observation_time(observed_at):
    if not aware_timestamp(observed_at) or observed_at > datetime.now(timezone.utc):
        raise ValueError("a nonfuture prompt inventory observation is required")


def _targets(plan):
    expired = [row for row, status in classify_prompt_versions(plan.inventory, plan.observed_at)
               if status is not None and status.startswith("expired_")]
    if len(expired) > plan.max_deletions:
        raise ValueError("expired versions exceed the approved deletion bound")
    # An expired current version can only be removed after all history for
    # that key is gone. Versions with unresolved age are retained.
    return sorted(expired, key=lambda row: (row.key, row.latest, row.modified_at, row.version))


def prepare_sweep(s3, *, owner: str, prefix: str, observed_at: datetime,
                  max_versions: int, max_deletions: int) -> SweepPlan:
    """Freeze the inventory and its policy cutoff without mutating storage."""
    _bounds(max_versions, max_deletions)
    _check_observation_time(observed_at)
    inventory = prompt_inventory(s3, owner=owner, prefix=prefix, observed_at=observed_at,
                                 max_versions=max_versions)
    plan = SweepPlan(owner, prefix, observed_at, max_versions, max_deletions, inventory)
    _targets(plan)
    return plan


def sweep(s3, plan: SweepPlan) -> int:
    """Delete exact versions and prove the expected survivors.

    The caller must hold the reviewed exclusive mutation scope while applying
    the plan. A retry may find prior target versions already gone. Any new
    version or change to a retained version invalidates the frozen inventory.
    """
    if not isinstance(plan, SweepPlan):
        raise ValueError("a frozen prompt sweep plan is required")
    _bounds(plan.max_versions, plan.max_deletions)
    _check_observation_time(plan.observed_at)
    if (len(plan.inventory) > plan.max_versions
            or len({(row.key, row.version) for row in plan.inventory}) != len(plan.inventory)
            or any(not row.key.startswith(plan.prefix) or not row.version or row.version == "null"
                   or row.modified_at > plan.observed_at for row in plan.inventory)):
        raise ValueError("invalid frozen prompt inventory")
    targets = _targets(plan)
    retained = set(plan.inventory).difference(targets)
    observed = set(prompt_inventory(s3, owner=plan.owner, prefix=plan.prefix, observed_at=plan.observed_at,
                                    max_versions=plan.max_versions))
    if not retained <= observed <= set(plan.inventory):
        raise ValueError("the prompt inventory changed after the sweep was planned")

    delete_reviewed_prompt_versions(s3, owner=plan.owner, targets=targets, observed=observed)

    actual = set(prompt_inventory(s3, owner=plan.owner, prefix=plan.prefix, observed_at=plan.observed_at,
                                  max_versions=plan.max_versions))
    if actual != retained:
        raise ValueError("prompt sweep did not reproduce the expected retained inventory")
    return len(targets)  # Verified absent, including targets removed before a retry.


def delete_reviewed_prompt_versions(s3, *, owner, targets, observed):
    """Delete reviewed versions in order without revealing any prior object."""
    bucket = f"foodtech-prompts-{owner}-dev"
    for row in targets:
        if row not in observed:
            continue
        if row.latest:
            # A latest marker or object must never expose a prior object.
            versions_left = [(entry["VersionId"], marker, entry["IsLatest"])
                             for entry, marker in list_s3_versions(s3, bucket, owner, row.key)
                             if entry["Key"] == row.key]
            if versions_left != [(row.version, row.marker, True)]:
                raise ValueError("cannot purge the current prompt version while other history is present")
        s3.delete_object(Bucket=bucket, ExpectedBucketOwner=owner, Key=row.key, VersionId=row.version)
