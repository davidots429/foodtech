"""Run one explicitly enabled Sydney development withdrawal expiry and lock."""

import json
import os
import re
import signal
import sys
from uuid import UUID

import boto3
from botocore.config import Config

from .deletion_registry_cipher import DeletionRegistryCipher
from .guarded_deletion import GuardedDeletion
from .identity_vault import IdentityVault
from .withdrawal_dispatch import WithdrawalDispatcher


PREFIX = "FOODTECH_WITHDRAWAL_EXPIRY_"
ACCOUNT = "573693340100"
REGION = "ap-southeast-2"
ROLE_NAME = "foodtech-withdrawal-expiry-task-dev"
ROLE_ARN = f"arn:aws:iam::{ACCOUNT}:role/{ROLE_NAME}"
AUTH = "foodtech-auth-sessions-dev"
VAULT = "foodtech-identity-vault-dev"
CAPSULE = "foodtech-link-capsule-dev"
REGISTRY = "foodtech-deletion-registry-dev"


def _expire(*_):
    raise TimeoutError("withdrawal expiry trial exceeded its limit")


def _configuration():
    if (os.getenv(PREFIX + "ENABLED") != "true"
            or os.getenv("AWS_EXECUTION_ENV") != "AWS_ECS_FARGATE"
            or os.getenv("AWS_REGION") != REGION or os.getenv("FOODTECH_STAGE") != "dev"
            or os.getenv(PREFIX + "ROLE_ARN") != ROLE_ARN):
        raise ValueError
    subject, request_id, vault_id, locator, role_id, key = (
        os.environ[PREFIX + field] for field in
        ("SUBJECT", "REQUEST_ID", "VAULT_ID", "CAPSULE_LOCATOR", "ROLE_ID", "LOCATOR_KEY_ARN")
    )
    if (any(str(UUID(value)) != value for value in (subject, request_id, vault_id))
            or not re.fullmatch(r"[A-Za-z0-9_-]{43}", locator)
            or not re.fullmatch(r"AROA[A-Z0-9]{17}", role_id)
            or not re.fullmatch(rf"arn:aws:kms:{REGION}:{ACCOUNT}:key/[a-f0-9]{{8}}(?:-[a-f0-9]{{4}}){{3}}-[a-f0-9]{{12}}", key)):
        raise ValueError
    return subject, request_id, (vault_id, locator), role_id, key


def _dispatcher(role_id, key, *, role_name=ROLE_NAME):
    session = boto3.Session(region_name=REGION)
    credentials = session.get_credentials()
    if credentials is None or credentials.method != "container-role":
        raise ValueError("ECS task credentials are required")
    config = Config(retries={"total_max_attempts": 1}, connect_timeout=3, read_timeout=5,
                    ignore_configured_endpoint_urls=True, account_id_endpoint_mode="disabled")
    caller = session.client("sts", config=config).get_caller_identity()
    target = re.fullmatch(rf"arn:aws:sts::{ACCOUNT}:assumed-role/{re.escape(role_name)}/([A-Za-z0-9+=,.@_-]{{2,64}})",
                          caller.get("Arn", ""))
    if caller.get("Account") != ACCOUNT or not target or caller.get("UserId") != f"{role_id}:{target[1]}":
        raise ValueError("unexpected withdrawal worker role")
    client = session.client("dynamodb", config=config)
    table = session.resource("dynamodb", config=config).Table(AUTH)
    tables = {"auth_table": AUTH, "vault_table": VAULT, "capsule_table": CAPSULE,
              "approved_purposes": frozenset({"BILLING"}), "client": client}
    identity = IdentityVault(**tables)
    deletion = GuardedDeletion(registry_table=REGISTRY, **tables)
    cipher = DeletionRegistryCipher(key, "dev", kms_client=session.client("kms", config=config))
    return WithdrawalDispatcher(auth_table=table, identity=identity, cipher=cipher, deletion=deletion)


def main() -> int:
    try:
        subject, request_id, target, role_id, key = _configuration()
    except (KeyError, ValueError):
        print("Explicit synthetic withdrawal scope and task configuration are required.", file=sys.stderr)
        return 2
    previous = signal.signal(signal.SIGALRM, _expire)
    signal.alarm(60)
    try:
        result = _dispatcher(role_id, key).step(subject=subject, request_id=request_id, synthetic_target=target)
        state = result["state"]
        if state not in {"LOCKED", "STALE", "NOT_DUE", "RECOVERY_REQUIRED"}:
            raise ValueError("unexpected withdrawal trial state")
    except Exception:
        # The write may have committed. Never print identifiers, SDK details or keys.
        print("Withdrawal expiry trial was not confirmed. Verify the exact target before retrying.", file=sys.stderr)
        return 1
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    print(json.dumps({"state": state, "deletion_complete": False}))
    return 0 if state == "LOCKED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
