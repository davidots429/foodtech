"""Check the version inventory of a scoped, isolated S3 restore destination.

The caller supplies a retained source history and keeps writers stopped on the
isolated destination. Verification cannot prove that earlier source versions
were never removed.
"""

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime
from itertools import groupby


from .dynamodb_restore_verification import aware_timestamp


class S3RestoreVerificationError(ValueError):
    """The destination does not match its expected version inventory."""


@dataclass(frozen=True)
class RestoredS3Version:
    key: str = field(repr=False)
    version_id: str = field(repr=False)
    delete_marker: bool
    latest: bool


@dataclass(frozen=True)
class S3RestoreInventory:
    object_versions: int
    delete_markers: int


def _validate_scope(source_bucket, restored_bucket, expected_owner, prefix):
    if (any(not isinstance(name, str) or not name for name in (source_bucket, restored_bucket))
            or source_bucket == restored_bucket or not isinstance(expected_owner, str)
            or not re.fullmatch(r"[0-9]{12}", expected_owner) or not isinstance(prefix, str)
            or prefix == "/" or not prefix.endswith("/")):
        raise ValueError("explicit isolated buckets, owner and prefix required")


def verify_s3_restored_versions(client, *, source_bucket: str, restored_bucket: str,
                                expected_owner: str, prefix: str,
                                expected: tuple[RestoredS3Version, ...]) -> S3RestoreInventory:
    """Require an exact multiversion match, including which version is current."""
    _validate_scope(source_bucket, restored_bucket, expected_owner, prefix)
    if not isinstance(expected, tuple):
        raise ValueError("explicit restored version manifest required")

    targets = {}
    keys, latest_keys = set(), set()
    for entry in expected:
        if (not isinstance(entry, RestoredS3Version) or not isinstance(entry.key, str)
                or not entry.key.startswith(prefix) or not isinstance(entry.version_id, str)
                or not entry.version_id or entry.version_id == "null"
                or type(entry.delete_marker) is not bool or type(entry.latest) is not bool):
            raise ValueError("invalid restored S3 manifest entry")
        identity = (entry.key, entry.version_id)
        if identity in targets or (entry.latest and entry.key in latest_keys):
            raise ValueError("ambiguous restored S3 manifest")
        targets[identity] = entry
        keys.add(entry.key)
        if entry.latest:
            latest_keys.add(entry.key)
    if keys != latest_keys:
        raise ValueError("restore manifest must identify the current version of every key")

    for row, delete_marker in list_s3_versions(client, restored_bucket, expected_owner, prefix):
        entry = targets.pop((row["Key"], row["VersionId"]), None)
        if entry is None or delete_marker is not entry.delete_marker or row.get("IsLatest") is not entry.latest:
            raise S3RestoreVerificationError("restored S3 version differs from the manifest")

    if targets:
        raise S3RestoreVerificationError("restored S3 version inventory is incomplete")
    delete_markers = sum(entry.delete_marker for entry in expected)
    return S3RestoreInventory(len(expected) - delete_markers, delete_markers)


def list_s3_versions(client, bucket_name, expected_owner, prefix):
    """Read the entire version and marker inventory for the supplied S3 scope."""
    bucket = {"Bucket": bucket_name, "ExpectedBucketOwner": expected_owner}
    if client.get_bucket_versioning(**bucket).get("Status") != "Enabled":
        raise S3RestoreVerificationError("S3 bucket versioning is unavailable")

    complete = False
    paginator = client.get_paginator("list_object_versions")
    for page in paginator.paginate(**bucket, Prefix=prefix):
        truncated = page.get("IsTruncated")
        if (complete or type(truncated) is not bool or page.get("CommonPrefixes")
                or page.get("Name", bucket_name) != bucket_name or page.get("Prefix", prefix) != prefix
                or (truncated and not (page.get("NextKeyMarker") and page.get("NextVersionIdMarker")))):
            raise S3RestoreVerificationError("incomplete S3 version listing")
        complete = not truncated
        for label, delete_marker in (("Versions", False), ("DeleteMarkers", True)):
            entries = page.get(label, [])
            if not isinstance(entries, list):
                raise S3RestoreVerificationError("invalid S3 version listing")
            for row in entries:
                if (not isinstance(row, dict) or not isinstance(row.get("Key"), str)
                        or not row["Key"].startswith(prefix) or not isinstance(row.get("VersionId"), str)
                        or not row["VersionId"] or type(row.get("IsLatest")) is not bool):
                    raise S3RestoreVerificationError("invalid S3 version entry")
                yield row, delete_marker
    if not complete:
        raise S3RestoreVerificationError("S3 version inventory is incomplete")


@dataclass(frozen=True)
class S3RecoveryVersionMapping:
    key: str = field(repr=False)
    source_version_id: str = field(repr=False)
    restored_version_id: str = field(repr=False)


def _source_history_at(client, bucket, owner, prefix, restore_at, max_history=None):
    if max_history is not None and (type(max_history) is not int or not 1 <= max_history <= 10000):
        raise ValueError("invalid S3 version history bound")
    history = {}
    seen = set()
    for row, marker in list_s3_versions(client, bucket, owner, prefix):
        if max_history is not None and len(seen) >= max_history:
            raise S3RestoreVerificationError("S3 source history exceeds the reviewed bound")
        stamp = row.get("LastModified")
        key, version = row["Key"], row["VersionId"]
        identity = (key, version)
        if not aware_timestamp(stamp) or identity in seen:
            raise S3RestoreVerificationError("missing time or duplicate version in S3 source history")
        seen.add(identity)
        if stamp <= restore_at:
            history.setdefault(key, []).append((stamp, version, marker, row["IsLatest"]))

    return history


def _source_versions_at(history):
    selected = {}
    for key, versions in history.items():
        newest_time = max(version[0] for version in versions)
        newest = [version for version in versions if version[0] == newest_time]
        if len(newest) > 1:
            newest = [version for version in newest if version[3]]
        if len(newest) != 1:
            raise S3RestoreVerificationError("latest S3 version at recovery point is ambiguous")
        latest = newest[0][1]
        for _, version, marker, _ in versions:
            selected[key, version] = (marker, version == latest)
    return selected


@dataclass(frozen=True)
class S3RecoveryStep:
    key: str = field(repr=False)
    source_version_id: str = field(repr=False)
    delete_marker: bool


@dataclass(frozen=True)
class S3RecoveryPlan:
    source_bucket: str = field(repr=False)
    restored_bucket: str = field(repr=False)
    expected_owner: str = field(repr=False)
    prefix: str = field(repr=False)
    restore_at: datetime
    steps: tuple[S3RecoveryStep, ...] = field(repr=False)


def plan_s3_recovery(client, *, source_bucket: str, restored_bucket: str, expected_owner: str,
                     prefix: str, restore_at: datetime, max_history: int | None = None) -> S3RecoveryPlan:
    """Plan oldest-first version and marker replay for each key, with no writes."""
    _validate_scope(source_bucket, restored_bucket, expected_owner, prefix)
    if not aware_timestamp(restore_at):
        raise ValueError("explicit S3 recovery point required")
    history = _source_history_at(client, source_bucket, expected_owner, prefix, restore_at, max_history)
    return S3RecoveryPlan(source_bucket, restored_bucket, expected_owner, prefix, restore_at, _recovery_steps(history))


def _recovery_steps(history):
    steps = []
    for key in sorted(history):
        versions = sorted(history[key], key=lambda row: row[0])
        for _, group in groupby(versions, key=lambda row: row[0]):
            tied = list(group)
            if len(tied) == 2 and tied[0][3] != tied[1][3]:
                tied.sort(key=lambda row: row[3])  # The current version was written last.
            elif len(tied) > 1:
                raise S3RestoreVerificationError("historical S3 version replay order is ambiguous")
            steps.extend(S3RecoveryStep(key, version, marker) for _, version, marker, _ in tied)
    return tuple(steps)


def _version_digest(client, bucket, owner, key, version, remaining=None):
    identity = {"Bucket": bucket, "ExpectedBucketOwner": owner, "Key": key, "VersionId": version}
    if remaining is not None:
        metadata = client.head_object(**identity)
        size = metadata.get("ContentLength")
        if (metadata.get("VersionId") != version or metadata.get("DeleteMarker") is True
                or type(size) is not int or not 0 <= size <= remaining[0]):
            raise S3RestoreVerificationError("S3 verification byte bound exceeded or unavailable")
    result = client.get_object(**identity)
    body = result.get("Body")
    if body is None:
        raise S3RestoreVerificationError("S3 object version content is unavailable")
    try:
        if result.get("VersionId") != version or result.get("DeleteMarker") is True:
            raise S3RestoreVerificationError("unexpected S3 object version content")
        if remaining is not None and (type(result.get("ContentLength")) is not int or result["ContentLength"] != size):
            raise S3RestoreVerificationError("S3 object size differs from its version metadata")
        digest = hashlib.sha256()
        count = 0
        for chunk in body.iter_chunks(chunk_size=1024 * 1024):
            count += len(chunk)
            if remaining is not None and count > size:
                raise S3RestoreVerificationError("S3 object exceeded its reviewed size")
            digest.update(chunk)
        if remaining is not None:
            if count != size:
                raise S3RestoreVerificationError("S3 object length could not be verified")
            remaining[0] -= count
        return digest.digest()
    finally:
        body.close()


def verify_s3_recovery_point(client, *, source_bucket: str, restored_bucket: str, expected_owner: str,
                             prefix: str, restore_at: datetime,
                             versions: tuple[S3RecoveryVersionMapping, ...],
                             plan: S3RecoveryPlan | None = None, max_history: int | None = None,
                             max_object_bytes: int | None = None,
                             expected_source_digests: dict[tuple[str, str], bytes] | None = None) -> S3RestoreInventory:
    """Match retained versions and object bytes at the cutoff to the destination."""
    _validate_scope(source_bucket, restored_bucket, expected_owner, prefix)
    if not aware_timestamp(restore_at) or not isinstance(versions, tuple):
        raise ValueError("explicit version mapping and recovery point required")

    if max_object_bytes is not None and (type(max_object_bytes) is not int or max_object_bytes <= 0):
        raise ValueError("positive S3 verification byte bound required")
    remaining = [max_object_bytes] if max_object_bytes is not None else None

    mapping = {}
    restored_ids = set()
    for item in versions:
        if (not isinstance(item, S3RecoveryVersionMapping) or not isinstance(item.key, str)
                or not item.key.startswith(prefix) or not isinstance(item.source_version_id, str)
                or not item.source_version_id or not isinstance(item.restored_version_id, str)
                or not item.restored_version_id or item.restored_version_id == "null"):
            raise ValueError("invalid S3 recovery version mapping")
        source = (item.key, item.source_version_id)
        restored = (item.key, item.restored_version_id)
        if source in mapping or restored in restored_ids:
            raise ValueError("ambiguous S3 recovery version mapping")
        mapping[source] = item.restored_version_id
        restored_ids.add(restored)

    if plan is not None:
        scope = (source_bucket, restored_bucket, expected_owner, prefix, restore_at)
        if not isinstance(plan, S3RecoveryPlan) or (
                plan.source_bucket, plan.restored_bucket, plan.expected_owner, plan.prefix, plan.restore_at) != scope:
            raise ValueError("S3 recovery plan is outside the expected scope")
    history = _source_history_at(client, source_bucket, expected_owner, prefix, restore_at, max_history)
    selected = _source_versions_at(history)
    if plan is not None:
        # Rebuild order against the same source listing used to validate the mapping.
        if plan.steps != _recovery_steps(history):
            raise S3RestoreVerificationError("S3 recovery plan no longer matches source history")
    if mapping.keys() != selected.keys():
        raise S3RestoreVerificationError("S3 recovery mapping differs from source versions at recovery point")

    if expected_source_digests is not None and expected_source_digests.keys() != {
        identifier for identifier, (marker, _) in selected.items() if not marker
    }:
        raise S3RestoreVerificationError("synthetic S3 source versions differ from the fixture")

    expected = tuple(RestoredS3Version(key, mapping[key, source_version], marker, latest)
                     for (key, source_version), (marker, latest) in selected.items())
    inventory = verify_s3_restored_versions(client, source_bucket=source_bucket, restored_bucket=restored_bucket,
                                            expected_owner=expected_owner, prefix=prefix, expected=expected)
    for (key, source_version), (marker, _) in selected.items():
        if marker:
            continue
        source_digest = _version_digest(client, source_bucket, expected_owner, key, source_version, remaining)
        if expected_source_digests is not None and source_digest != expected_source_digests[key, source_version]:
            raise S3RestoreVerificationError("synthetic S3 source bytes differ from the fixture")
        restored_digest = _version_digest(client, restored_bucket, expected_owner, key, mapping[key, source_version], remaining)
        if source_digest != restored_digest:
            raise S3RestoreVerificationError("restored S3 object bytes differ from the original version")
    return inventory
