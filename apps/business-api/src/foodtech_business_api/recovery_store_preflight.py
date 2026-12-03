"""Verify the common restore point of a reviewed, isolated development store set."""

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from .dynamodb_restore_verification import verify_restored_table
from .s3_restore_verification import S3RecoveryVersionMapping, verify_s3_recovery_point

REGION = "ap-southeast-2"
CORE_SOURCES = {
    "identity_vault": "foodtech-identity-vault",
    "link_capsule": "foodtech-link-capsule",
    "billing_ledger": "foodtech-billing-ledger",
}


def _unique_manifest_fields(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError("duplicate recovery manifest field")
        fields[key] = value
    return fields


@dataclass(frozen=True)
class RecoveryStoreSet:
    account: str
    restore_at: datetime
    tables: tuple[tuple[str, str], ...] = field(repr=False)
    source_bucket: str = field(repr=False)
    restored_bucket: str = field(repr=False)
    prefix: str = field(repr=False)
    versions: tuple[S3RecoveryVersionMapping, ...] = field(repr=False)

    @classmethod
    def from_manifest(cls, manifest):
        account = manifest["account"]
        recovery_id = manifest["recovery_id"]
        point = manifest["restore_at"]
        if (not re.fullmatch("[0-9]{12}", account) or str(UUID(recovery_id)) != recovery_id
                or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", point)):
            raise ValueError("invalid recovery identity or UTC point")
        restore_at = datetime.fromisoformat(point)
        tables = manifest["tables"]
        if not isinstance(tables, dict) or not CORE_SOURCES.keys() <= tables.keys():
            raise ValueError("Identity Vault, Link Capsule and billing ledger are required")

        arn_prefix = f"arn:aws:dynamodb:{REGION}:{account}:table/"
        bindings = []
        for purpose, row in sorted(tables.items()):
            if not re.fullmatch("[a-z][a-z0-9_]{0,63}", purpose):
                raise ValueError("invalid store purpose")
            source, restored = row["source_arn"], row["restored_arn"]
            match = re.fullmatch(re.escape(arn_prefix) + r"(foodtech-[a-z0-9-]+)-dev", source)
            if (not match or match[1] == "foodtech-deletion-registry" or "-restore-" in match[1]
                    or restored != f"{arn_prefix}{match[1]}-restore-{recovery_id}"):
                raise ValueError("invalid development restore table binding")
            if purpose in CORE_SOURCES and match[1] != CORE_SOURCES[purpose]:
                raise ValueError("wrong source table for required purpose")
            bindings.append((source, restored))
        if len({source for source, _ in bindings}) != len(bindings):
            raise ValueError("one physical table cannot stand in for several stores")

        objects = manifest["s3"]
        source_bucket, restored_bucket = objects["source_bucket"], objects["restored_bucket"]
        prefix = objects["prefix"]
        if (source_bucket == restored_bucket
                or any(not re.fullmatch(r"foodtech-[a-z0-9-]{0,49}[a-z0-9]-dev", name)
                       for name in (source_bucket, restored_bucket))
                or len(prefix) > 900 or not re.fullmatch(r"(?:[A-Za-z0-9_-]+/)+", prefix)):
            raise ValueError("invalid isolated S3 scope")
        if not isinstance(objects["versions"], list):
            raise ValueError("explicit S3 version mapping is required")
        versions = tuple(S3RecoveryVersionMapping(
            row["key"], row["source_version_id"], row["restored_version_id"]) for row in objects["versions"])
        return cls(account, restore_at, tuple(bindings), source_bucket, restored_bucket, prefix, versions)

    def verify(self, *, dynamodb, s3):
        for source, restored in self.tables:
            verify_restored_table(dynamodb, source_arn=source, restored_arn=restored, restore_at=self.restore_at)
        objects = verify_s3_recovery_point(
            s3, source_bucket=self.source_bucket, restored_bucket=self.restored_bucket,
            expected_owner=self.account, prefix=self.prefix, restore_at=self.restore_at, versions=self.versions,
        )
        return {
            "status": "STORE_PROVENANCE_VERIFIED",
            "restore_at": self.restore_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
            "dynamodb_tables": len(self.tables),
            "s3_object_versions": objects.object_versions,
            "s3_delete_markers": objects.delete_markers,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, help="reviewed isolated development store and version manifest")
    args = parser.parse_args()
    try:
        scope = RecoveryStoreSet.from_manifest(json.loads(
            args.manifest.read_text(encoding="utf-8"), object_pairs_hook=_unique_manifest_fields,
        ))
        session = boto3.Session(region_name=REGION)
        config = Config(connect_timeout=5, read_timeout=15, proxies={}, ignore_configured_endpoint_urls=True,
                        retries={"mode": "standard", "total_max_attempts": 2}, account_id_endpoint_mode="disabled")
        caller = session.client("sts", config=config).get_caller_identity()
        if caller.get("Account") != scope.account:
            raise ValueError("caller account does not match the reviewed set")
        result = scope.verify(
            dynamodb=session.client("dynamodb", config=config), s3=session.client("s3", config=config),
        )
    except (OSError, TypeError, ValueError, KeyError, AttributeError, BotoCoreError, ClientError):
        print("Recovery store provenance verification failed.", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
