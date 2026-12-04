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
from .s3_recovery_journal import S3RecoveryJournal, S3RecoveryJournalConflict
from .s3_restore_verification import plan_s3_recovery, verify_s3_recovery_point
from .synthetic_restore_cleanup import verified_cleanup_digest
from .synthetic_restore_fixture import (
    AFTER_S3_CONTENT, BUCKET_PREFIX, PREFIX, fixture_buckets, fixture_s3_digests, fixture_tables,
    recovery_journal_arn, verify_fixture_tables,
)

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
    attempt_id: str = field(repr=False)
    plan_digest: str = field(repr=False)
    mapping_key_arn: str = field(repr=False)
    restored_key_arn: str = field(repr=False)
    max_steps: int
    fixture_id: str | None = field(default=None, repr=False)

    @classmethod
    def from_manifest(cls, manifest):
        account = manifest["account"]
        recovery_id = manifest["recovery_id"]
        point = manifest["restore_at"]
        if (not re.fullmatch("[0-9]{12}", account) or str(UUID(recovery_id)) != recovery_id
                or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", point)):
            raise ValueError("invalid recovery identity or UTC point")
        restore_at = datetime.fromisoformat(point)
        names = {"account", "recovery_id", "restore_at", "tables", "s3"}
        if set(manifest) not in (names, names | {"synthetic_fixture"}):
            raise ValueError("invalid recovery manifest fields")
        synthetic = "synthetic_fixture" in manifest
        if synthetic and manifest["synthetic_fixture"] is not True:
            raise ValueError("synthetic fixture requires explicit true")
        tables = manifest["tables"]
        if not isinstance(tables, dict) or not CORE_SOURCES.keys() <= tables.keys():
            raise ValueError("Identity Vault, Link Capsule and billing ledger are required")

        arn_prefix = f"arn:aws:dynamodb:{REGION}:{account}:table/"
        bindings = []
        if synthetic and tables != fixture_tables(account, recovery_id):
            raise ValueError("synthetic tables must match the exact same-run fixture scope")
        for purpose, row in sorted(tables.items()):
            if not re.fullmatch("[a-z][a-z0-9_]{0,63}", purpose):
                raise ValueError("invalid store purpose")
            source, restored = row["source_arn"], row["restored_arn"]
            if synthetic:
                bindings.append((source, restored))
                continue
            match = re.fullmatch(re.escape(arn_prefix) + r"(foodtech-[a-z0-9-]+)-dev", source)
            if (not match or match[1] == "foodtech-deletion-registry" or "-restore-" in match[1]
                    or match[1].startswith("foodtech-synrestore-")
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
        if synthetic:
            if (source_bucket, restored_bucket) != fixture_buckets(recovery_id) or prefix != PREFIX:
                raise ValueError("synthetic S3 buckets and prefix must match the same-run fixture")
        elif source_bucket.startswith(BUCKET_PREFIX) or restored_bucket.startswith(BUCKET_PREFIX):
            raise ValueError("synthetic buckets require an explicit fixture")
        if set(objects) != {"source_bucket", "restored_bucket", "prefix", "journal_attempt_id",
                            "replay_plan_digest", "mapping_key_arn", "restored_key_arn", "max_steps"}:
            raise ValueError("verified S3 journal scope is required instead of a supplied version map")
        attempt_id, digest = objects["journal_attempt_id"], objects["replay_plan_digest"]
        mapping_key, restored_key = objects["mapping_key_arn"], objects["restored_key_arn"]
        max_steps = objects["max_steps"]
        key_pattern = rf"arn:aws:kms:{REGION}:{account}:key/(?:[a-f0-9-]{{36}}|mrk-[a-f0-9]{{32}})"
        if (str(UUID(attempt_id)) != attempt_id or not re.fullmatch(r"[a-f0-9]{64}", digest)
                or mapping_key == restored_key or any(not re.fullmatch(key_pattern, key)
                                                      for key in (mapping_key, restored_key))
                or type(max_steps) is not int or not 1 <= max_steps <= 10000):
            raise ValueError("invalid reviewed S3 replay journal scope")
        return cls(account, restore_at, tuple(bindings), source_bucket, restored_bucket, prefix,
                   attempt_id, digest, mapping_key, restored_key, max_steps, recovery_id if synthetic else None)

    def verify(self, *, dynamodb, s3, kms, max_object_bytes=None):
        for source, restored in self.tables:
            verify_restored_table(dynamodb, source_arn=source, restored_arn=restored, restore_at=self.restore_at)
        if self.fixture_id is not None:
            verify_fixture_tables(dynamodb, self.account, self.fixture_id)
        objects, cleanup_digest = self._verify_s3(dynamodb=dynamodb, s3=s3, kms=kms,
                                                   max_object_bytes=max_object_bytes)
        return {
            "status": ("SYNTHETIC_STORE_PROVENANCE_VERIFIED" if self.fixture_id is not None
                       else "STORE_PROVENANCE_VERIFIED"),
            "restore_at": self.restore_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
            "dynamodb_tables": len(self.tables),
            "s3_object_versions": objects.object_versions,
            "s3_delete_markers": objects.delete_markers,
            **({"synthetic_cleanup_evidence_sha256": cleanup_digest} if cleanup_digest is not None else {}),
        }

    def verify_synthetic_s3_leg(self, *, dynamodb, s3, kms, max_object_bytes):
        """Verify only S3 and its encrypted fixture journal, never the DynamoDB restore or release."""
        if self.fixture_id is None or not 5 <= self.max_steps <= 10:
            raise ValueError("explicit bounded synthetic S3 recovery fixture required")
        objects, inventory_digest = self._verify_s3(dynamodb=dynamodb, s3=s3, kms=kms,
                                                     max_object_bytes=max_object_bytes)
        if (objects.object_versions, objects.delete_markers) != (3, 1) or inventory_digest is None:
            raise ValueError("exact complete synthetic S3 inventory required")
        return {
            "status": "SYNTHETIC_S3_LEG_VERIFIED",
            "run": self.fixture_id,
            "attempt": self.attempt_id,
            "plan_digest": self.plan_digest,
            "restore_at": self.restore_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
            "s3_object_versions": objects.object_versions,
            "s3_delete_markers": objects.delete_markers,
            "s3_inventory_sha256": inventory_digest,
            "dynamodb_restore_verified": False,
            "deletion_authorized": False,
            "release_authorized": False,
        }

    def _verify_s3(self, *, dynamodb, s3, kms, max_object_bytes):
        if self.fixture_id is not None:
            if max_object_bytes is not None and type(max_object_bytes) is not int:
                raise ValueError("positive S3 verification byte bound required")
            total = min(1024, max_object_bytes) if max_object_bytes is not None else 1024
            max_object_bytes = total - len(AFTER_S3_CONTENT)
            if max_object_bytes <= 0:
                raise ValueError("S3 verification byte bound must include the post-cutoff fixture")
        scope = {"source_bucket": self.source_bucket, "restored_bucket": self.restored_bucket,
                 "expected_owner": self.account, "prefix": self.prefix, "restore_at": self.restore_at,
                 "max_history": self.max_steps}
        plan = plan_s3_recovery(s3, **scope)
        table_arn = recovery_journal_arn(self.account, self.source_bucket, self.restored_bucket, self.prefix)
        journal = S3RecoveryJournal(client=dynamodb, table_arn=table_arn, key_arn=self.mapping_key_arn,
                                    kms_client=kms)
        options = {"attempt_id": self.attempt_id, "plan": plan, "expected_digest": self.plan_digest,
                   "restored_kms_key": self.restored_key_arn, "max_steps": self.max_steps}
        expected = fixture_s3_digests(plan) if self.fixture_id is not None else None
        versions = journal.read_verified(**options)
        objects = verify_s3_recovery_point(s3, **scope, versions=versions, plan=plan,
                                           max_object_bytes=max_object_bytes, expected_source_digests=expected)
        cleanup_digest = (verified_cleanup_digest(s3, run=self.fixture_id, plan=plan, mappings=versions,
                                                  attempt_id=self.attempt_id, plan_digest=self.plan_digest)
                          if self.fixture_id is not None else None)
        if journal.read_verified(**options) != versions:
            raise S3RecoveryJournalConflict("S3 recovery journal changed during verification")
        return objects, cleanup_digest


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
            kms=session.client("kms", config=config),
        )
    except (OSError, TypeError, ValueError, KeyError, AttributeError, BotoCoreError, ClientError, S3RecoveryJournalConflict):
        print("Recovery store provenance verification failed.", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
