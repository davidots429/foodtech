"""Receive at most one external AI Claim Check message per task invocation."""

import os
import re
import sys
from datetime import datetime, timezone

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from .claim_check_queue import ClaimConflict
from .claim_runtime import ClaimRuntimeSettings, KEY_ARN, REGION
from .external_claim_worker import ExternalClaimWorker
from .provider import LiteLLMProvider
from .registry import DynamoRegistry, RegistryConflict
from .service import GatewayService
from .vault import DynamoCredentialVault


def run_once(environment):
    if (environment.get("FOODTECH_AI_CLAIM_WORKER_ENABLED") != "true"
            or environment.get("FOODTECH_EXTERNAL_EXECUTION_ENABLED") != "true"):
        raise ValueError("AI claim worker is disabled")

    settings = ClaimRuntimeSettings.load(environment)
    registry_table = environment.get("FOODTECH_AI_REGISTRY_TABLE", "")
    auth_table = environment.get("FOODTECH_AUTH_TABLE", "")
    vault_table = environment.get("FOODTECH_CREDENTIAL_VAULT_TABLE", "")
    configured_keys = environment.get("FOODTECH_CREDENTIAL_KMS_KEY_ARNS", "")
    vault_keys = {key.strip() for key in configured_keys.split(",") if key.strip()}
    if (not all(re.fullmatch(r"[A-Za-z0-9_.-]{3,255}", name)
                for name in (registry_table, auth_table, vault_table))
            or len({registry_table, auth_table, vault_table, settings.table}) != 4
            or not vault_keys or settings.envelope_key in vault_keys
            or any(not (match := re.fullmatch(KEY_ARN, key)) or match[1] != settings.account for key in vault_keys)):
        raise ValueError("invalid AI claim worker registry or vault settings")

    session = boto3.session.Session(region_name=REGION)
    dynamodb, kms, sqs = session.client("dynamodb"), session.client("kms"), session.client("sqs")
    resource = session.resource("dynamodb")
    period = datetime.now(timezone.utc).strftime("%Y-%m")
    registry = DynamoRegistry(registry_table, period, auth_table=auth_table, client=dynamodb, resource=resource,
                              claim_worker=True)
    vault = DynamoCredentialVault(vault_table, "dev", vault_keys, resource=resource, kms_client=kms)
    service = GatewayService(registry, vault=vault, provider=LiteLLMProvider())
    queue = settings.queue(registry, sqs=sqs, kms=kms)
    messages = queue.receive()
    if not messages:
        return "EMPTY"
    return ExternalClaimWorker(queue=queue, service=service).process(messages[0])


def main() -> None:
    try:
        outcome = run_once(os.environ)
    except (ClientError, BotoCoreError, ClaimConflict, RegistryConflict, ValueError, OSError):
        print("AI_CLAIM_WORKER_FAILED", file=sys.stderr)
        raise SystemExit(1) from None
    print(outcome)
    if outcome in {"RETRY", "RETRY_UNAVAILABLE"}:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
