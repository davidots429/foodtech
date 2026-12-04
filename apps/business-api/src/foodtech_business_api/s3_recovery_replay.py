"""Replay a vetted S3 version history into a fresh, isolated destination prefix."""

import re
from collections.abc import Callable

from .s3_restore_verification import (
    S3RecoveryPlan,
    S3RecoveryVersionMapping,
    S3RestoreInventory,
    S3RestoreVerificationError,
    _version_digest,
    plan_s3_recovery,
    verify_s3_recovery_point,
    verify_s3_restored_versions,
)
from .synthetic_restore_fixture import fixture_s3_digests, is_fixture_replay

_COPY_OBJECT_MAX_BYTES = 5 * 1024**3


def replay_s3_recovery(client, *, plan: S3RecoveryPlan, restored_kms_key: str,
                       claim_destination: Callable[[S3RecoveryPlan], None],
                       record_mapping: Callable[[S3RecoveryVersionMapping], None]) -> S3RestoreInventory:
    """Execute one fresh replay into a prefix whose writer lease the caller owns.

    The claim must atomically reserve the destination prefix for one attempt
    and exclude every other writer, lifecycle change and promotion. The mapping
    sink persists each result before returning. An uncertain copy, marker or
    journal write ends the attempt and its prefix remains reserved and isolated.
    """
    if not isinstance(plan, S3RecoveryPlan) or not callable(claim_destination) or not callable(record_mapping):
        raise ValueError("explicit S3 recovery plan, exclusive claim and mapping recorder required")
    if not isinstance(plan.expected_owner, str) or not re.fullmatch(r"[0-9]{12}", plan.expected_owner):
        raise ValueError("explicit S3 recovery bucket owner required")
    key_pattern = rf"arn:aws:kms:ap-southeast-2:{plan.expected_owner}:key/[A-Za-z0-9-]+"
    if not isinstance(restored_kms_key, str) or not re.fullmatch(key_pattern, restored_kms_key):
        raise ValueError("explicit recovery KMS key in the bucket account required")
    if (client.meta.config.retries or {}).get("total_max_attempts") != 1:
        raise ValueError("S3 recovery requires an SDK client with automatic retries disabled")

    scope = {
        "source_bucket": plan.source_bucket, "restored_bucket": plan.restored_bucket,
        "expected_owner": plan.expected_owner, "prefix": plan.prefix,
    }
    restore_scope = {**scope, "restore_at": plan.restore_at}
    synthetic = is_fixture_replay(plan.source_bucket, plan.restored_bucket, plan.prefix)
    if synthetic:
        budget = [1024]
        # Validate the approved immutable source versions before claiming the journal or writing a destination.
        for (key, version), expected in fixture_s3_digests(plan).items():
            actual = _version_digest(client, plan.source_bucket, plan.expected_owner, key, version, budget)
            if actual != expected:
                raise S3RestoreVerificationError("synthetic replay source bytes differ from the fixture")
    if plan_s3_recovery(client, **restore_scope, max_history=10 if synthetic else None) != plan:
        raise S3RestoreVerificationError("S3 recovery plan no longer matches source history")
    claim_destination(plan)
    verify_s3_restored_versions(client, **scope, expected=())

    for step in plan.steps:
        if step.delete_marker:
            continue
        metadata = client.head_object(Bucket=plan.source_bucket, ExpectedBucketOwner=plan.expected_owner,
                                      Key=step.key, VersionId=step.source_version_id)
        size = metadata.get("ContentLength")
        if (metadata.get("VersionId") != step.source_version_id or metadata.get("DeleteMarker") is True
                or type(size) is not int or not 0 <= size <= _COPY_OBJECT_MAX_BYTES):
            raise S3RestoreVerificationError("S3 source version cannot be replayed with a single copy")

    mappings = []
    for step in plan.steps:
        destination = {"Bucket": plan.restored_bucket, "ExpectedBucketOwner": plan.expected_owner, "Key": step.key}
        if step.delete_marker:
            response = client.delete_object(**destination)
            if response.get("DeleteMarker") is not True:
                raise S3RestoreVerificationError("S3 replay did not acknowledge a new delete marker")
        else:
            response = client.copy_object(**destination, ExpectedSourceBucketOwner=plan.expected_owner,
                CopySource={"Bucket": plan.source_bucket, "Key": step.key, "VersionId": step.source_version_id},
                ServerSideEncryption="aws:kms", SSEKMSKeyId=restored_kms_key)
            if (not response.get("CopyObjectResult") or response.get("ServerSideEncryption") != "aws:kms"
                    or response.get("SSEKMSKeyId") != restored_kms_key):
                raise S3RestoreVerificationError("S3 replay did not acknowledge an encrypted copy")
        version = response.get("VersionId")
        if not isinstance(version, str) or not version or version == "null":
            raise S3RestoreVerificationError("S3 replay did not acknowledge the new version ID")
        mapping = S3RecoveryVersionMapping(step.key, step.source_version_id, version)
        record_mapping(mapping)
        mappings.append(mapping)

    return verify_s3_recovery_point(client, **restore_scope, versions=tuple(mappings), plan=plan,
                                   max_history=10 if synthetic else None,
                                   max_object_bytes=1024 if synthetic else None,
                                   expected_source_digests=fixture_s3_digests(plan) if synthetic else None)
