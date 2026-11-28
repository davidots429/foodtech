"""Record source cleanup evidence for one locked development account."""

import json
import os
import re
import sys
import time
from uuid import UUID

import boto3
from botocore.config import Config

from .deletion_checkpoint_cipher import DeletionCheckpointCipher
from .deletion_progress import DeletionProgressStore
from .deletion_writer_fence import DeletionWriterFence
from .source_access_deletion_proof import SourceAccessDeletionProof
from .source_grant_deletion import DynamoSourceGrantDeletion
from .source_grant_inventory import SourceGrantInventory
from .subject_identity import valid_subject
from .withdrawal_identity_worker import deadline


def record_source_access(*, proof, writer_fence, subject, request_id, expected_epoch, max_writes):
    """Preserve the reference list before certifying that its catalog is empty."""
    if writer_fence.store is not proof.inventory.store:
        raise ValueError("source proof and writer fence must use the same progress store")
    scope = {"subject": subject, "request_id": request_id}
    fence = writer_fence.snapshot(**scope)
    if fence is None:
        return {"state": "WAITING_FOR_WRITER_FENCE", "checkpoint_writes": 0}

    scope["expected_epoch"] = expected_epoch
    capture = proof.inventory.capture(**scope, max_writes=max_writes)
    if capture["state"] == "IN_PROGRESS":
        return {"state": "CAPTURING", "checkpoint_writes": capture["writes"]}
    if capture["state"] != "CAPTURED":
        raise ValueError("unexpected source inventory state")

    proof.record_verified(**scope, registry_version=fence.registry_version,
        policy_version=fence.policy_version, writer_fence_digest=fence.verification_digest)
    return {"state": "SOURCE_ACCESS_VERIFIED", "checkpoint_writes": capture["writes"]}


def configured_worker():
    role_name = "foodtech-source-access-proof-task-dev"
    if os.getenv("FOODTECH_SOURCE_ACCESS_PROOF_ENABLED") != "true" or \
            os.getenv("AWS_EXECUTION_ENV") != "AWS_ECS_FARGATE":
        raise ValueError("explicit ECS source access proof configuration required")
    role = re.fullmatch(rf"arn:aws:iam::([0-9]{{12}}):role/{role_name}",
                        os.getenv("FOODTECH_SOURCE_ACCESS_PROOF_ROLE_ARN", ""))
    if role is None:
        raise ValueError("reviewed source access proof role required")
    account = role[1]
    key_arn = os.getenv("FOODTECH_SOURCE_ACCESS_CHECKPOINT_KEY_ARN", "")
    if not re.fullmatch(rf"arn:aws:kms:ap-southeast-2:{account}:key/[A-Za-z0-9-]+", key_arn):
        raise ValueError("same-account checkpoint key required")

    region = "ap-southeast-2"
    session = boto3.Session(region_name=region)
    credentials = session.get_credentials()
    if credentials is None or credentials.method != "container-role":
        raise ValueError("ECS task credentials required")
    config = Config(retries={"mode": "standard", "total_max_attempts": 2}, connect_timeout=5,
                    read_timeout=15, proxies={}, ignore_configured_endpoint_urls=True,
                    account_id_endpoint_mode="disabled")
    sts = session.client("sts", config=config, endpoint_url=f"https://sts.{region}.amazonaws.com")
    identity = sts.get_caller_identity()
    expected = rf"arn:aws:sts::{account}:assumed-role/{role_name}/[A-Za-z0-9+=,.@_-]{{2,64}}"
    if identity.get("Account") != account or not re.fullmatch(expected, identity.get("Arn", "")):
        raise ValueError("unexpected source access proof caller")

    dynamodb = session.client("dynamodb", config=config, endpoint_url=f"https://dynamodb.{region}.amazonaws.com")
    kms = session.client("kms", config=config, endpoint_url=f"https://kms.{region}.amazonaws.com")
    auth, registry, progress, catalog = ("foodtech-auth-sessions-dev", "foodtech-deletion-registry-dev",
                                         "foodtech-deletion-progress-dev", "foodtech-source-access-dev")
    store = DeletionProgressStore(auth_table=auth, registry_table=registry, progress_table=progress, client=dynamodb)
    deletion = DynamoSourceGrantDeletion(auth_table=auth, catalog_table=catalog, registry_table=registry,
                                         client=dynamodb, clock=lambda: int(time.time()))
    cipher = DeletionCheckpointCipher(key_arn, "dev", kms_client=kms,
                                      source_table_arn=f"arn:aws:dynamodb:{region}:{account}:table/{catalog}")
    inventory = SourceGrantInventory(deletion=deletion, progress_store=store, cipher=cipher)
    return SourceAccessDeletionProof(account=account, inventory=inventory), DeletionWriterFence(store)


def main():
    try:
        subject = os.environ["FOODTECH_SOURCE_ACCESS_PROOF_SUBJECT"]
        request_id = os.environ["FOODTECH_SOURCE_ACCESS_PROOF_REQUEST_ID"]
        epoch = int(os.environ["FOODTECH_SOURCE_ACCESS_PROOF_AUTH_EPOCH"])
        writes = int(os.getenv("FOODTECH_SOURCE_ACCESS_PROOF_MAX_WRITES", "2"))
        seconds = int(os.getenv("FOODTECH_SOURCE_ACCESS_PROOF_MAX_SECONDS", "120"))
        if (not valid_subject(subject) or str(UUID(request_id)) != request_id or not 1 <= epoch < 2**63
                or not 1 <= writes <= 10 or not 10 <= seconds <= 600):
            raise ValueError
    except (KeyError, ValueError):
        print("Explicit valid source access proof scope and bounds required.", file=sys.stderr)
        return 2
    try:
        with deadline(seconds):
            proof, fence = configured_worker()
            result = record_source_access(proof=proof, writer_fence=fence, subject=subject, request_id=request_id,
                                          expected_epoch=epoch, max_writes=writes)
    except Exception:
        print("Source access proof could not be recorded. Reconcile the request before retrying.", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0 if result["state"] == "SOURCE_ACCESS_VERIFIED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
