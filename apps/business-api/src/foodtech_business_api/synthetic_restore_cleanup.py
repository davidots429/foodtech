"""Plan or explicitly execute cleanup of a fully verified synthetic S3 trial.

The caller must first close every ordinary writer and install a reviewed cleanup
policy. Use a Sydney-bound client with SDK retries disabled for execution. This
module never changes policies, deletes a bucket, or recovers a partial deletion.
"""

from collections import Counter
from dataclasses import dataclass
import hashlib
import hmac
import json
import re
from uuid import UUID

from .synthetic_restore_fixture import PREFIX, REGION, fixture_buckets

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


def _inventory(client, account, buckets):
    rows = []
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
                rows.append(_version(bucket, value.get("Key"), value.get("VersionId"), marker))
    return _unique_versions(rows)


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
