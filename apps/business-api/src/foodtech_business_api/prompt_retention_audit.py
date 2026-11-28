"""Read-only residual checks for versioned development prompt storage."""

import argparse
import json
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from itertools import groupby

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from .dynamodb_restore_verification import aware_timestamp
from .s3_restore_verification import list_s3_versions
from .withdrawal_identity_worker import deadline

REGION = "ap-southeast-2"
OBJECT_RETENTION = timedelta(days=90)
NONCURRENT_RETENTION = timedelta(days=7)


def audit(s3, *, owner: str, prefix: str, observed_at: datetime) -> dict[str, int]:
    if (not isinstance(owner, str) or not re.fullmatch("[0-9]{12}", owner)
            or not isinstance(prefix, str) or len(prefix) > 900 or not re.fullmatch(r"(?:[A-Za-z0-9_-]+/)*", prefix)
            or not aware_timestamp(observed_at)):
        raise ValueError("an explicit development prompt scope and observation time are required")
    bucket = f"foodtech-prompts-{owner}-dev"
    inventory = defaultdict(dict)
    for row, marker in list_s3_versions(s3, bucket, owner, prefix):
        key, version, stamp = row["Key"], row["VersionId"], row.get("LastModified")
        if version in inventory[key] or version == "null" or not aware_timestamp(stamp) or stamp > observed_at:
            raise ValueError("version metadata differs from the reviewed observation")
        inventory[key][version] = (stamp, marker, row["IsLatest"])

    counts = dict(object_versions=0, delete_markers=0, expired_current_objects=0, expired_noncurrent_objects=0,
                  expired_noncurrent_markers=0, expired_delete_markers=0, unresolved_noncurrent_age=0)
    object_cutoff = observed_at - OBJECT_RETENTION
    noncurrent_cutoff = observed_at - NONCURRENT_RETENTION
    for versions in inventory.values():
        items = sorted(versions.values(), key=lambda row: row[0], reverse=True)
        latest = [row for row in items if row[2]]
        if len(latest) != 1 or latest[0][0] != items[0][0]:
            raise ValueError("the current S3 version is missing or inconsistent")
        if len(items) == 1 and latest[0][1]:
            counts["expired_delete_markers"] += 1

        newer_stamp = items[0][0]
        for stamp, group in groupby(items, key=lambda row: row[0]):
            cohort = tuple(group)
            upper_bound = stamp if any(row[2] for row in cohort) else newer_stamp
            for _, marker, is_latest in cohort:
                counts["delete_markers" if marker else "object_versions"] += 1
                object_expired = not marker and stamp <= object_cutoff
                if is_latest:
                    counts["expired_current_objects"] += int(object_expired)
                elif object_expired or upper_bound <= noncurrent_cutoff:
                    counts["expired_noncurrent_markers" if marker else "expired_noncurrent_objects"] += 1
                # An earlier successor may already have disappeared. The
                # surviving list supplies an upper bound, not a write history.
                elif stamp <= noncurrent_cutoff:
                    counts["unresolved_noncurrent_age"] += 1
            newer_stamp = stamp
    return counts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account", required=True)
    parser.add_argument("--prefix", required=True, help="approved prefix or an explicit empty value for the entire bucket")
    args = parser.parse_args()
    try:
        with deadline(600):
            config = Config(retries={"mode": "standard", "total_max_attempts": 2}, connect_timeout=5, read_timeout=15,
                            proxies={}, ignore_configured_endpoint_urls=True, account_id_endpoint_mode="disabled")
            session = boto3.Session(region_name=REGION)
            caller = session.client("sts", config=config).get_caller_identity()
            if caller.get("Account") != args.account:
                raise ValueError("caller account differs from the approved account")
            observed_at = datetime.now(timezone.utc)
            counts = audit(session.client("s3", config=config), owner=args.account,
                           prefix=args.prefix, observed_at=observed_at)
    except (BotoCoreError, ClientError, TimeoutError, TypeError, ValueError, KeyError):
        print("Prompt retention inventory could not be verified.", file=sys.stderr)
        return 1
    print(json.dumps({"observed_at": observed_at.isoformat(), **counts}, sort_keys=True))
    return 2 if any(counts[name] for name in counts if name.startswith(("expired_", "unresolved_"))) else 0


if __name__ == "__main__":
    raise SystemExit(main())
