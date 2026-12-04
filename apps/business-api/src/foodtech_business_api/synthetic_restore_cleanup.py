"""Plan or explicitly execute cleanup of a fully verified synthetic S3 trial.

The caller must first close every ordinary writer and install a reviewed cleanup
policy. Use a Sydney-bound client with SDK retries disabled for execution. This
module never changes policies, deletes a bucket, or recovers a partial deletion.
"""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import re
from uuid import UUID

from .s3_restore_verification import S3RecoveryPlan, S3RecoveryVersionMapping, _version_digest
from .synthetic_restore_fixture import AFTER_S3_CONTENT, PREFIX, REGION, fixture_buckets

_DELETED = f"{PREFIX}deleted.txt"
_REPLACED = f"{PREFIX}replaced.txt"
_KEYS = frozenset((_DELETED, _REPLACED))
_FIELDS = {"schema", "region", "account", "run", "source_bucket", "restored_bucket", "source_receipts", "restored_receipts"}
_RECEIPT_FIELDS = {"key", "version_id", "delete_marker"}


class SyntheticRestoreCleanupError(ValueError):
    pass


@dataclass(frozen=True, order=True)
class CleanupVersion:
    bucket: str
    key: str
    version_id: str
    delete_marker: bool


@dataclass(frozen=True)
class CleanupPlan:
    digest: str
    pending: tuple[CleanupVersion, ...]
    already_empty: bool


def _version(bucket, key, version_id, delete_marker):
    if (not isinstance(key, str) or key not in _KEYS or type(delete_marker) is not bool
            or not isinstance(version_id, str) or not version_id or version_id == "null"
            or not re.fullmatch(r"[!-~]{1,1024}", version_id)
            or any(char in version_id for char in "${}")):
        raise SyntheticRestoreCleanupError("unexpected key or version in synthetic cleanup inventory")
    return CleanupVersion(bucket, key, version_id, delete_marker)


def _unique_versions(rows):
    if len({(row.bucket, row.key, row.version_id) for row in rows}) != len(rows):
        raise SyntheticRestoreCleanupError("duplicate version in synthetic cleanup inventory")
    return frozenset(rows)


def _freeze(verified):
    if (not isinstance(verified, dict) or set(verified) != _FIELDS or type(verified["schema"]) is not int
            or verified["schema"] != 1 or verified["region"] != REGION):
        raise SyntheticRestoreCleanupError("unexpected synthetic cleanup manifest or region")
    account, run = verified["account"], verified["run"]
    if (not isinstance(account, str) or not re.fullmatch(r"[0-9]{12}", account)
            or not isinstance(run, str) or not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", run)
            or str(UUID(run)) != run):
        raise SyntheticRestoreCleanupError("explicit canonical run and owner required")
    buckets = fixture_buckets(run)
    if (verified["source_bucket"], verified["restored_bucket"]) != buckets:
        raise SyntheticRestoreCleanupError("both bucket names must match the exact synthetic run")

    owned = []
    for bucket, receipts, replaced_count in zip(
        buckets, (verified["source_receipts"], verified["restored_receipts"]), (3, 2), strict=True,
    ):
        if not isinstance(receipts, list) or len(receipts) != replaced_count + 2:
            raise SyntheticRestoreCleanupError("complete verified receipt inventory is required")
        rows = []
        for receipt in receipts:
            if not isinstance(receipt, dict) or set(receipt) != _RECEIPT_FIELDS:
                raise SyntheticRestoreCleanupError("unexpected synthetic cleanup receipt fields")
            rows.append(_version(bucket, receipt["key"], receipt["version_id"], receipt["delete_marker"]))
        _unique_versions(rows)
        if Counter((row.key, row.delete_marker) for row in rows) != {
            (_DELETED, False): 1, (_DELETED, True): 1, (_REPLACED, False): replaced_count,
        }:
            raise SyntheticRestoreCleanupError("receipts do not match the public synthetic fixture shape")
        owned.extend(rows)

    if sum(len(row.version_id) for row in owned) > 1500:
        raise SyntheticRestoreCleanupError("verified receipts exceed the IAM policy size allowance")

    # Delete actual object versions before markers, so removing a marker does not
    # expose an older version of the deleted key. Order is independent of list order.
    ordered = tuple(sorted(owned, key=lambda row: (row.delete_marker, row)))
    data = ["foodtech.synthetic-s3-restore.cleanup", 1, REGION, account, run, *buckets,
            [[row.bucket, row.key, row.version_id, row.delete_marker] for row in ordered]]
    digest = hashlib.sha256(json.dumps(data, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()
    return account, buckets, ordered, digest


def _check_buckets(client, account, buckets):
    for bucket in buckets:
        bound = {"Bucket": bucket, "ExpectedBucketOwner": account}
        if client.get_bucket_location(**bound).get("LocationConstraint") != REGION:
            raise SyntheticRestoreCleanupError("synthetic cleanup bucket is outside the reviewed region")
        if client.get_bucket_versioning(**bound).get("Status") != "Enabled":
            raise SyntheticRestoreCleanupError("synthetic cleanup requires enabled versioning")


def _inventory_entries(client, account, buckets):
    rows = {}
    for bucket in buckets:
        # Complete whole-bucket inventory. More than a page cannot be this fixture.
        response = client.list_object_versions(Bucket=bucket, ExpectedBucketOwner=account, MaxKeys=10)
        if (response.get("Name") != bucket or response.get("IsTruncated") is not False
                or any(response.get(field) for field in (
                    "Prefix", "Delimiter", "CommonPrefixes", "KeyMarker", "VersionIdMarker", "NextKeyMarker", "NextVersionIdMarker",
                ))):
            raise SyntheticRestoreCleanupError("complete unfiltered bucket inventory was not confirmed")
        for field, marker in (("Versions", False), ("DeleteMarkers", True)):
            values = response.get(field, [])
            if not isinstance(values, list) or len(values) > 5:
                raise SyntheticRestoreCleanupError("unexpected synthetic cleanup inventory size")
            for value in values:
                if not isinstance(value, dict):
                    raise SyntheticRestoreCleanupError("unexpected synthetic cleanup inventory entry")
                row = _version(bucket, value.get("Key"), value.get("VersionId"), marker)
                if row in rows:
                    raise SyntheticRestoreCleanupError("duplicate version in synthetic cleanup inventory")
                rows[row] = value
    _unique_versions(rows)
    return rows


def _inventory(client, account, buckets):
    return frozenset(_inventory_entries(client, account, buckets))


def _receipt(row):
    return {"key": row.key, "version_id": row.version_id, "delete_marker": row.delete_marker}


def _manifest(account, run, buckets, source_rows, restored_rows):
    return {"schema": 1, "region": REGION, "account": account, "run": run,
            "source_bucket": buckets[0], "restored_bucket": buckets[1],
            "source_receipts": source_rows, "restored_receipts": restored_rows}


def _valid_scope(account, run):
    return (isinstance(account, str) and re.fullmatch(r"[0-9]{12}", account)
            and isinstance(run, str) and re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", run))


def _evidence_scope(account, run, attempt_id, plan_digest, restore_at):
    if (not _valid_scope(account, run) or not isinstance(attempt_id, str)
            or not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", attempt_id)
            or not isinstance(plan_digest, str) or not re.fullmatch(r"[a-f0-9]{64}", plan_digest)):
        raise SyntheticRestoreCleanupError("canonical fixture and replay evidence scope required")
    if isinstance(restore_at, str):
        try:
            restore_at = datetime.fromisoformat(restore_at)
        except ValueError as error:
            raise SyntheticRestoreCleanupError("canonical UTC restore evidence required") from error
    if (not isinstance(restore_at, datetime) or restore_at.utcoffset() != timezone.utc.utcoffset(None)
            or restore_at.microsecond):
        raise SyntheticRestoreCleanupError("canonical UTC restore evidence required")
    return ["foodtech.synthetic-s3-restore.cleanup-evidence.v1", account, run, attempt_id, plan_digest,
            restore_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")]


def _evidence_digest(scope, inventory_digest):
    content = json.dumps([*scope, inventory_digest], ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(content.encode("ascii")).hexdigest()


def verified_cleanup_digest(client, *, run, plan, mappings, attempt_id, plan_digest) -> str:
    """Commit the full synthetic inventory after authenticated replay/body verification.

    The historical verifier has already checked the four mappings and bodies.
    This proves the exact same mapped target versions are the whole target, and
    also checks the one additional, literal public post-cutoff source version.
    """
    if (not isinstance(plan, S3RecoveryPlan) or not _valid_scope(plan.expected_owner, run)
            or not isinstance(mappings, tuple) or len(mappings) != 4
            or any(not isinstance(item, S3RecoveryVersionMapping) for item in mappings)):
        raise SyntheticRestoreCleanupError("reviewed synthetic S3 plan required")
    account = plan.expected_owner
    evidence = _evidence_scope(account, run, attempt_id, plan_digest, plan.restore_at)
    buckets = fixture_buckets(run)
    if (plan.source_bucket, plan.restored_bucket, plan.prefix) != (*buckets, PREFIX):
        raise SyntheticRestoreCleanupError("cleanup evidence does not match the reviewed synthetic S3 plan")
    observed = _inventory_entries(client, account, buckets)
    source, target = (set(row for row in observed if row.bucket == bucket) for bucket in buckets)
    earlier = {_version(buckets[0], item.key, item.source_version_id, item.delete_marker) for item in plan.steps}
    mapper = {(item.key, item.source_version_id): item.restored_version_id for item in mappings}
    if len(earlier) != 4 or set(mapper) != {(row.key, row.version_id) for row in earlier}:
        raise SyntheticRestoreCleanupError("cleanup evidence requires the four authenticated mappings")
    expected_target = {_version(buckets[1], row.key, mapper[row.key, row.version_id], row.delete_marker)
                       for row in earlier}
    if len(expected_target) != 4 or target != expected_target or not earlier < source or len(source) != 5:
        raise SyntheticRestoreCleanupError("whole source or target inventory differs from the reviewed fixture")
    after, = source - earlier
    try:
        if (after.key != _REPLACED or after.delete_marker or observed[after].get("IsLatest") is not True
                or not all(observed[row]["LastModified"] <= plan.restore_at for row in earlier)
                or not observed[after]["LastModified"] > plan.restore_at):
            raise SyntheticRestoreCleanupError("post-cutoff version differs from reviewed fixture")
        for row in earlier:
            marker_latest = row.key == _DELETED and row.delete_marker
            if observed[row].get("IsLatest") is not marker_latest:
                raise SyntheticRestoreCleanupError("source latest markers differ from the reviewed fixture")
    except (KeyError, TypeError) as error:
        raise SyntheticRestoreCleanupError("cleanup evidence requires service timestamps for all source versions") from error
    if _version_digest(client, buckets[0], account, after.key, after.version_id,
                       [len(AFTER_S3_CONTENT)]) != hashlib.sha256(AFTER_S3_CONTENT).digest():
        raise SyntheticRestoreCleanupError("post-cutoff bytes differ from the public fixture")
    inventory_digest = freeze_cleanup_receipts(
        _manifest(account, run, buckets, [_receipt(row) for row in source], [_receipt(row) for row in target]),
    )
    return _evidence_digest(evidence, inventory_digest)


def plan_cleanup_from_evidence(client, *, account, run, source_receipts, attempt_id, plan_digest, restore_at,
                               verified_digest: str) -> dict:
    """Recover a manifest without ever inventing ownership from a fresh listing.

    The caller supplies authenticated source seed receipts and the exact digest from
    the reviewed verifier Task execution and log stream. It must first authenticate
    that Task, its pinned definition/image and the successful terminal result. This
    evidence digest is not the later cleanup authorization and this function never writes.
    """
    if not isinstance(verified_digest, str) or not re.fullmatch(r"[a-f0-9]{64}", verified_digest):
        raise SyntheticRestoreCleanupError("canonical fixture scope and verifier evidence digest required")
    evidence = _evidence_scope(account, run, attempt_id, plan_digest, restore_at)
    buckets = fixture_buckets(run)
    _check_buckets(client, account, buckets)
    observed = _inventory(client, account, buckets)
    restored = sorted(row for row in observed if row.bucket == buckets[1])
    manifest = _manifest(account, run, buckets, source_receipts, [_receipt(row) for row in restored])
    _, _, expected, inventory_digest = _freeze(manifest)
    if not hmac.compare_digest(_evidence_digest(evidence, inventory_digest), verified_digest):
        raise SyntheticRestoreCleanupError("live receipts do not match the bound verifier evidence")
    if observed != frozenset(expected):
        raise SyntheticRestoreCleanupError("whole inventory differs from frozen verifier evidence and seed receipts")
    return _manifest(account, run, buckets, [_receipt(row) for row in expected if row.bucket == buckets[0]],
                     manifest["restored_receipts"])


def _plan_live(client, account, buckets, ordered, digest):
    _check_buckets(client, account, buckets)
    observed = _inventory(client, account, buckets)
    if not observed:
        return CleanupPlan(digest, (), True)
    if observed != frozenset(ordered):
        raise SyntheticRestoreCleanupError("inventory differs from the complete verified cleanup receipts")
    return CleanupPlan(digest, ordered, False)


def plan_cleanup(client, verified) -> CleanupPlan:
    """Read both whole buckets and build the canonical, reviewable deletion plan."""
    return _plan_live(client, *_freeze(verified))


def _check_cleanup_policies(client, account, run, buckets, ordered):
    role = f"arn:aws:iam::{account}:role/foodtech-synrestore-{run}-clean"
    for index, bucket in enumerate(buckets):
        try:
            policy = json.loads(client.get_bucket_policy(Bucket=bucket, ExpectedBucketOwner=account)["Policy"])
            rows = policy["Statement"]
            indexed = {row.get("Sid"): row for row in rows if row.get("Sid")}
            if len(indexed) != sum(bool(row.get("Sid")) for row in rows):
                raise ValueError("duplicated policy statement identifier")
            own = [row for row in ordered if row.bucket == bucket]
            def binding(sid, resource, action, condition=None):
                statement = indexed[sid]
                actions = statement["Action"]
                actual = statement["Resource"]
                if (statement["Effect"] != "Deny" or
                        (actual if isinstance(actual, list) else [actual]) != [resource] or
                        statement["Principal"] not in ("*", {"AWS": "*"}) or
                        set(actions if isinstance(actions, list) else [actions]) != set(action) or
                        statement.get("Condition") != condition):
                    raise ValueError("unexpected cleanup policy statement")
            root = f"arn:aws:s3:::{bucket}/"
            binding("KeepVersioningAndRetentionStable", root[:-1],
                    ("s3:PutBucketVersioning", "s3:PutLifecycleConfiguration", "s3:PutReplicationConfiguration"))
            purge = ("s3:DeleteObjectVersion",)
            binding("OnlyReviewedCleanupRoleDeletesVersions", root + "*", purge,
                    {"ArnNotEquals": {"aws:PrincipalArn": role}})
            for sid, key in (("PinReplacedVersions", _REPLACED), ("PinDeletedVersions", _DELETED),
                             ("DenyUnreviewedVersionIds", None)):
                matched = [row.version_id for row in own if key is None or row.key == key]
                condition = indexed[sid]["Condition"]
                ids = condition["StringNotEquals"]["s3:versionid"]
                if not isinstance(ids, list) or sorted(ids) != sorted(matched):
                    raise ValueError("unexpected reviewed version IDs")
                binding(sid, root + (key or "*"), purge, {"StringNotEquals": {"s3:versionid": ids}})
            binding("SyntheticObjectWritesRequireReviewedSeeder" if index == 0 else "RestrictReplayWrites",
                    root + "*",
                    ("s3:PutObject", "s3:DeleteObject") if index == 0 else
                    ("s3:PutObject", "s3:DeleteObject", "s3:PutObjectTagging"))
        except (ValueError, TypeError, KeyError, AttributeError):
            raise SyntheticRestoreCleanupError("both exact cleanup policies must be active before deleting") from None


def _require_absent_automated_mutation(client, account, buckets):
    for bucket in buckets:
        for call, absent in ((client.get_bucket_lifecycle_configuration, "NoSuchLifecycleConfiguration"),
                             (client.get_bucket_replication, "ReplicationConfigurationNotFoundError")):
            try:
                call(Bucket=bucket, ExpectedBucketOwner=account)
            except Exception as error:
                # AWS does not return an empty rules array for absent configuration.
                details = getattr(error, "response", {})
                if (details.get("Error", {}).get("Code") == absent and
                        details.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404):
                    continue
                raise
            raise SyntheticRestoreCleanupError("lifecycle and replication must both be absent before cleanup")


def _approved(frozen, approved_digest):
    digest = frozen[3]
    if (not isinstance(approved_digest, str) or not re.fullmatch(r"[a-f0-9]{64}", approved_digest)
            or not hmac.compare_digest(approved_digest, digest)):
        raise SyntheticRestoreCleanupError("approval must name the exact frozen cleanup plan digest")
    return frozen


def freeze_cleanup_receipts(verified) -> str:
    """Hash the verified receipts before requesting the two cleanup policy changes."""
    return _freeze(verified)[3]


def cleanup_cdk_inventory(verified, *, approved_digest: str) -> dict:
    """Build the bucket-version context argument from the same approved receipt set."""
    _, buckets, ordered, _ = _approved(_freeze(verified), approved_digest)
    return {bucket: [{"key": row.key, "version_id": row.version_id, "delete_marker": row.delete_marker}
                     for row in ordered if row.bucket == bucket] for bucket in buckets}


def execute_cleanup(client, verified, *, approved_digest: str) -> int:
    """Recheck the frozen plan, delete each exact version once, confirm absence.

    A fresh call on two empty buckets returns zero; any nonempty partial state
    stops. An error, including ambiguous SDK failure, never triggers a retry.
    """
    account, buckets, ordered, digest = _approved(_freeze(verified), approved_digest)
    plan = _plan_live(client, account, buckets, ordered, digest)
    if plan.already_empty:
        return 0
    _check_cleanup_policies(client, account, verified["run"], buckets, ordered)
    _require_absent_automated_mutation(client, account, buckets)
    remaining = set(plan.pending)
    for row in plan.pending:
        response = client.delete_object(Bucket=row.bucket, Key=row.key, VersionId=row.version_id,
                                        ExpectedBucketOwner=account)
        if (response.get("VersionId", row.version_id) != row.version_id
                or ("DeleteMarker" in response and response["DeleteMarker"] is not row.delete_marker)):
            raise SyntheticRestoreCleanupError("delete response did not match the reviewed version")
        remaining.remove(row)
        if _inventory(client, account, buckets) != remaining:
            raise SyntheticRestoreCleanupError("inventory changed during cleanup; stop without retrying")
    return len(plan.pending)
