"""Run one pre-reviewed S3 recovery under the isolated ECS task role."""

import json
import os
import re
import sys
from dataclasses import asdict
from datetime import datetime
from uuid import UUID

import boto3
from botocore.config import Config

from .s3_recovery_journal import S3RecoveryJournal, s3_recovery_plan_digest
from .s3_restore_verification import plan_s3_recovery
from .synthetic_restore_fixture import is_fixture_replay, recovery_journal_arn
from .withdrawal_identity_worker import deadline

_REGION = "ap-southeast-2"


def configured_replay():
    if os.getenv("FOODTECH_S3_RECOVERY_ENABLED") != "true" or os.getenv("AWS_EXECUTION_ENV") != "AWS_ECS_FARGATE":
        raise ValueError("explicit S3 recovery task configuration required")
    role = re.fullmatch(r"arn:aws:iam::([0-9]{12}):role/(foodtech-s3-recovery-task-dev)",
                        os.getenv("FOODTECH_S3_RECOVERY_ROLE_ARN", ""))
    if not role:
        raise ValueError("reviewed S3 recovery role required")

    def config(name):
        return os.getenv("FOODTECH_S3_RECOVERY_" + name, "")

    source, restored, prefix = config("SOURCE_BUCKET"), config("RESTORED_BUCKET"), config("PREFIX")
    if (source == restored or any(not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", name)
                                  for name in (source, restored))
            or len(prefix) > 900 or not re.fullmatch(r"(?:[A-Za-z0-9_-]+/)+", prefix)):
        raise ValueError("reviewed isolated bucket scope required")
    synthetic = is_fixture_replay(source, restored, prefix)
    attempt, point, digest = config("ATTEMPT_ID"), config("RESTORE_AT"), config("PLAN_DIGEST")
    if (str(UUID(attempt)) != attempt or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", point)
            or not re.fullmatch(r"[a-f0-9]{64}", digest)):
        raise ValueError("reviewed S3 recovery attempt and plan digest required")
    restore_at = datetime.fromisoformat(point)
    mapping_key, restored_key = config("MAPPING_KEY_ARN"), config("RESTORED_KEY_ARN")
    key_pattern = rf"arn:aws:kms:{_REGION}:{role[1]}:key/(?:[a-f0-9-]{{36}}|mrk-[a-f0-9]{{32}})"
    if mapping_key == restored_key or any(not re.fullmatch(key_pattern, key) for key in (mapping_key, restored_key)):
        raise ValueError("separate reviewed restore and mapping KMS keys required")

    session = boto3.Session(region_name=_REGION)
    credentials = session.get_credentials()
    if credentials is None or credentials.method != "container-role":
        raise ValueError("ECS task credentials required")

    def client(service, attempts=2):
        cfg = Config(retries={"mode": "standard", "total_max_attempts": attempts}, connect_timeout=5,
                     read_timeout=15, proxies={}, ignore_configured_endpoint_urls=True,
                     account_id_endpoint_mode="disabled", response_checksum_validation="when_required")
        return session.client(service, config=cfg, endpoint_url=f"https://{service}.{_REGION}.amazonaws.com")

    caller = client("sts").get_caller_identity()
    expected = rf"arn:aws:sts::{role[1]}:assumed-role/{role[2]}/[A-Za-z0-9+=,.@_-]{{2,64}}"
    if caller.get("Account") != role[1] or not re.fullmatch(expected, caller.get("Arn", "")):
        raise ValueError("unexpected S3 recovery credentials")

    s3 = client("s3", attempts=1)
    plan = plan_s3_recovery(s3, source_bucket=source, restored_bucket=restored,
                            expected_owner=role[1], prefix=prefix, restore_at=restore_at, max_history=10 if synthetic else None)
    if s3_recovery_plan_digest(plan, restored_key) != digest:
        raise ValueError("S3 recovery plan differs from the reviewed digest")
    journal = S3RecoveryJournal(client=client("dynamodb"),
        table_arn=recovery_journal_arn(role[1], source, restored, prefix),
        key_arn=mapping_key, kms_client=client("kms"))
    return journal.replay(s3, plan=plan, restored_kms_key=restored_key, attempt_id=attempt)


def main():
    try:
        with deadline(600):
            result = configured_replay()
    except ValueError:
        print("S3 recovery stopped. Review configuration and isolation before any new attempt.", file=sys.stderr)
        return 2
    except Exception:
        print("S3 recovery failed. Keep the destination isolated.", file=sys.stderr)
        return 1
    print(json.dumps(asdict(result), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
