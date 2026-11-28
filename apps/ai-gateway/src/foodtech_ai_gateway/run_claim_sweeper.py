"""Run one bounded AI Claim Check recovery sweep in development."""

import json
import os
import sys
import time
from dataclasses import asdict

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from .claim_expiry_sweep import sweep_expired_claims
from .claim_runtime import REGION


def main() -> None:
    if (os.getenv("FOODTECH_AI_CLAIM_SWEEP_ENABLED") != "true"
            or os.getenv("FOODTECH_STAGE", "dev") != "dev"
            or os.getenv("FOODTECH_AI_CLAIM_TABLE") != "foodtech-ai-claims-dev"):
        print("AI_CLAIM_SWEEP_DISABLED", file=sys.stderr)
        raise SystemExit(1)
    try:
        client = boto3.session.Session(region_name=REGION).client("dynamodb")
        report = sweep_expired_claims(client, table_name="foodtech-ai-claims-dev", now=int(time.time()))
    except (ClientError, BotoCoreError, ValueError, OSError):
        print("AI_CLAIM_SWEEP_FAILED", file=sys.stderr)
        raise SystemExit(1) from None
    print(json.dumps(asdict(report), sort_keys=True))


if __name__ == "__main__":
    main()
