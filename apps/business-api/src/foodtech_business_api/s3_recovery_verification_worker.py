"""Verify one reviewed recovery set with the dedicated, read-only Fargate role."""

import hashlib
import hmac
import json
import os
import re
import sys

import boto3
from botocore.config import Config

from .recovery_store_preflight import REGION, RecoveryStoreSet, _unique_manifest_fields
from .withdrawal_identity_worker import deadline


def verify_configured(*, synthetic_s3_only=False):
    manifest = os.environ.get("FOODTECH_S3_VERIFY_MANIFEST", "")
    expected_hash = os.environ.get("FOODTECH_S3_VERIFY_MANIFEST_SHA256", "")
    max_bytes = os.environ.get("FOODTECH_S3_VERIFY_MAX_BYTES", "")
    if (os.environ.get("AWS_EXECUTION_ENV") != "AWS_ECS_FARGATE"
            or os.environ.get("FOODTECH_S3_VERIFY_ENABLED") != "true"
            or not 1 <= len(manifest) <= 16384
            or not hmac.compare_digest(hashlib.sha256(manifest.encode()).hexdigest(), expected_hash)
            or not re.fullmatch(r"[1-9]\d{0,8}", max_bytes, flags=re.ASCII)):
        raise ValueError("explicit reviewed S3 verification task required")
    scope = RecoveryStoreSet.from_manifest(json.loads(manifest, object_pairs_hook=_unique_manifest_fields))
    if synthetic_s3_only and (scope.fixture_id is None or not 5 <= scope.max_steps <= 10):
        raise ValueError("explicit bounded synthetic S3 recovery fixture required")
    session = boto3.Session(region_name=REGION)
    credentials = session.get_credentials()
    if credentials is None or credentials.method != "container-role":
        raise ValueError("ECS task credentials required")
    # The verifier compares the pinned bodies itself. Do not request extra KMS-encrypted checksum metadata.
    config = Config(connect_timeout=5, read_timeout=15, proxies={}, ignore_configured_endpoint_urls=True,
                    account_id_endpoint_mode="disabled", retries={"mode": "standard", "total_max_attempts": 1},
                    response_checksum_validation="when_required")

    def client(service):
        return session.client(service, config=config, endpoint_url=f"https://{service}.{REGION}.amazonaws.com")

    caller = client("sts").get_caller_identity()
    expected = rf"arn:aws:sts::{scope.account}:assumed-role/foodtech-s3-recovery-verify-task-dev/[A-Za-z0-9+=,.@_-]{{2,64}}"
    if caller.get("Account") != scope.account or not re.fullmatch(expected, caller.get("Arn", "")):
        raise ValueError("unexpected S3 verification task credentials")
    verify = scope.verify_synthetic_s3_leg if synthetic_s3_only else scope.verify
    return verify(dynamodb=client("dynamodb"), s3=client("s3"), kms=client("kms"), max_object_bytes=int(max_bytes))


def main(*, synthetic_s3_only=False):
    try:
        with deadline(300):
            result = verify_configured(synthetic_s3_only=synthetic_s3_only)
    except Exception:
        print("S3 recovery evidence could not be verified. Leave the recovery set isolated.", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
