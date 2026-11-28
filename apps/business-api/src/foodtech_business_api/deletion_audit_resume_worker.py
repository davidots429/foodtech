"""Resume one durable deletion audit command with the reviewed ECS task role."""

import json
import os
import re
import sys

import boto3
from botocore.config import Config

from .deletion_audit_chain import DeletionAuditChain
from .deletion_audit_dispatch import DeletionAuditDispatcher
from .withdrawal_identity_worker import deadline

_REGION = "ap-southeast-2"
_ROLE_NAME = "foodtech-deletion-audit-publisher-dev"


def configured_resume():
    if (os.getenv("FOODTECH_DELETION_AUDIT_RESUME_ENABLED") != "true"
            or os.getenv("AWS_EXECUTION_ENV") != "AWS_ECS_FARGATE"):
        raise ValueError("explicit deletion audit Fargate configuration required")
    role = re.fullmatch(rf"arn:aws:iam::([0-9]{{12}}):role/{_ROLE_NAME}",
                        os.getenv("FOODTECH_DELETION_AUDIT_ROLE_ARN", ""))
    if role is None:
        raise ValueError("reviewed deletion audit role required")
    account = role[1]
    key = os.getenv("FOODTECH_DELETION_AUDIT_STORAGE_KEY_ARN", "")
    key_scope = rf"arn:aws:kms:{_REGION}:{account}:key/(?:[a-f0-9]{{8}}(?:-[a-f0-9]{{4}}){{3}}-[a-f0-9]{{12}}|mrk-[a-f0-9]{{32}})"
    if not re.fullmatch(key_scope, key):
        raise ValueError("reviewed same-account audit bucket key required")

    session = boto3.Session(region_name=_REGION)
    credentials = session.get_credentials()
    if credentials is None or credentials.method != "container-role":
        raise ValueError("ECS task credentials required")

    def client(service, attempts=2):
        config = Config(retries={"mode": "standard", "total_max_attempts": attempts},
                        connect_timeout=5, read_timeout=15, proxies={}, ignore_configured_endpoint_urls=True,
                        account_id_endpoint_mode="disabled")
        return session.client(service, config=config, endpoint_url=f"https://{service}.{_REGION}.amazonaws.com")

    identity = client("sts").get_caller_identity()
    assumed_role = rf"arn:aws:sts::{account}:assumed-role/{_ROLE_NAME}/[A-Za-z0-9+=,.@_-]{{2,64}}"
    if identity.get("Account") != account or not re.fullmatch(assumed_role, identity.get("Arn", "")):
        raise ValueError("unexpected audit publisher identity")
    chain = DeletionAuditChain(client("s3", attempts=1), owner=account, storage_key_arn=key)
    publisher = DeletionAuditDispatcher(client("dynamodb"), chain, owner=account)
    return publisher.resume_pending()


def main():
    try:
        with deadline(120):
            head = configured_resume()
    except Exception:
        print("Deletion audit resume stopped. Inspect the reserved command before retrying.", file=sys.stderr)
        return 1
    print(json.dumps({"resumed": int(head is not None)}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
