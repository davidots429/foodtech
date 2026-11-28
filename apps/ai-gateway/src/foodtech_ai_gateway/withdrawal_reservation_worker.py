"""Reconcile never-authorized external AI calls for one locked withdrawal."""

import json
import os
import re
import signal
import sys
from datetime import datetime, timezone
from uuid import UUID

import boto3
from botocore.config import Config

from .registry import DynamoRegistry, RegistryConflict


def _validate_scope(subject, request_id):
    if not isinstance(subject, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", subject):
        raise ValueError("explicit withdrawal subject required")
    if not isinstance(request_id, str) or str(UUID(request_id)) != request_id:
        raise ValueError("explicit withdrawal request required")


def _require_withdrawal(inventory, *, subject, request_id, deletion_registry_table):
    auth_key = inventory._av({"pk": f"USER#{subject}"})
    request_key = inventory._av({"pk": "REGISTRY", "sk": f"REQ#{request_id}"})
    response = inventory.client.transact_get_items(TransactItems=[
        {"Get": {"TableName": inventory.auth_table, "Key": auth_key,
                 "ProjectionExpression": "pk, suspended, deletion_lock_request"}},
        {"Get": {"TableName": deletion_registry_table, "Key": request_key,
                 "ProjectionExpression": "pk, sk, request_id, #status, reconciliation_hold_until",
                 "ExpressionAttributeNames": {"#status": "status"}}},
    ])
    rows = response.get("Responses")
    if not isinstance(rows, list) or len(rows) != 2 or any(not isinstance(row, dict) for row in rows):
        raise RegistryConflict("withdrawal lock unavailable")
    auth, registry = (row.get("Item") for row in rows)
    request = {"S": request_id}
    if (not auth or not registry or auth.get("pk") != auth_key["pk"]
            or auth.get("suspended") != {"BOOL": True} or auth.get("deletion_lock_request") != request
            or any(registry.get(name) != value for name, value in request_key.items())
            or registry.get("status") != {"S": "DELETING"} or registry.get("request_id") != request
            or "reconciliation_hold_until" in registry):
        raise RegistryConflict("withdrawal lock unavailable")


def run_pass(*, inventory, registry_for, deletion_registry_table, subject, request_id, page_size, max_pages,
             target=None):
    """Enumerate only this subject's active markers and return counts."""
    _validate_scope(subject, request_id)
    if (not isinstance(deletion_registry_table, str) or not deletion_registry_table
            or deletion_registry_table in {inventory.table_name, inventory.auth_table}
            or type(page_size) is not int or not 1 <= page_size <= 100
            or type(max_pages) is not int or not 1 <= max_pages <= 100):
        raise ValueError("invalid withdrawal reservation worker bounds")
    scope = {"subject": subject, "request_id": request_id, "deletion_registry_table": deletion_registry_table}
    counts = {"pages": 0, "reconciled": 0, "deferred": 0, "finished_scan": False, "deletion_complete": False}
    if target is not None:
        counts["target_observed"] = False
    cursor = None
    for _ in range(max_pages):
        _require_withdrawal(inventory, **scope)
        if target is None:
            page = inventory.active_execution_keys(subject, limit=page_size, cursor=cursor)
        else:
            marker_key = {"pk": f"ACTIVE#{subject}", "sk": f"EXEC#{target[0]}"}
            marker = inventory.table.get_item(Key=marker_key, ProjectionExpression="pk, sk",
                                              ConsistentRead=True).get("Item")
            if marker is not None and marker != marker_key:
                raise RegistryConflict("unexpected targeted active marker")
            page = {"keys": [marker_key["sk"]] if marker is not None else [], "next_cursor": None}
        keys, next_cursor = page["keys"], page["next_cursor"]
        if (not isinstance(keys, list) or len(keys) > page_size or any(
            not isinstance(key, str) or not 6 <= len(key) <= 261 or not key.startswith("EXEC#") for key in keys
        ) or keys != sorted(set(keys)) or (cursor is not None and keys and keys[0] <= cursor)
                or (next_cursor is not None and (not keys or next_cursor != keys[-1]))):
            raise RegistryConflict("invalid active reservation page")
        counts["pages"] += 1
        for key in keys:
            if target is not None:
                counts["target_observed"] = True
            row = inventory.table.get_item(Key={"pk": key, "sk": "META"}, ConsistentRead=True,
                ProjectionExpression="pk, sk, tenant_id, #state, reserved_provider, external_dispatch_protocol, "
                                     "external_dispatch_period, external_dispatch_authorized",
                ExpressionAttributeNames={"#state": "state"}).get("Item")
            if row is not None and (row.get("pk"), row.get("sk"), row.get("tenant_id")) != (key, "META", subject):
                raise RegistryConflict("active reservation metadata outside withdrawal scope")
            period = row.get("external_dispatch_period") if row else None
            if (not row or row.get("state") != "RESERVED" or row.get("external_dispatch_protocol") != "MARKER_V1"
                    or "external_dispatch_authorized" in row or not isinstance(period, str)
                    or not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", period)
                    or (target is not None and (period, row.get("reserved_provider")) != target[1:])):
                counts["deferred"] += 1
                continue
            registry = registry_for(period)
            if (registry.period != period or registry.table_name != inventory.table_name
                    or registry.auth_table != inventory.auth_table or registry.client is not inventory.client):
                raise RegistryConflict("accounting registry differs from withdrawal scope")
            try:
                registry.reconcile_unstarted_external(key.removeprefix("EXEC#"), **scope)
            except RegistryConflict:
                counts["deferred"] += 1
            else:
                counts["reconciled"] += 1
        if next_cursor is None:
            counts["finished_scan"] = True
            break
        cursor = next_cursor
    return counts


def configured_worker():
    role_name = "foodtech-external-dispatch-recovery-task-dev"
    if (os.getenv("FOODTECH_EXTERNAL_DISPATCH_RECOVERY_ENABLED") != "true"
            or os.getenv("AWS_EXECUTION_ENV") != "AWS_ECS_FARGATE"):
        raise ValueError("explicit ECS recovery configuration required")
    role = re.fullmatch(rf"arn:aws:iam::([0-9]{{12}}):role/{role_name}",
                        os.getenv("FOODTECH_EXTERNAL_DISPATCH_RECOVERY_ROLE_ARN", ""))
    if role is None:
        raise ValueError("reviewed external dispatch recovery role required")
    account, region = role[1], "ap-southeast-2"
    session = boto3.Session(region_name=region)
    credentials = session.get_credentials()
    if credentials is None or credentials.method != "container-role":
        raise ValueError("ECS task credentials required")
    config = Config(retries={"mode": "standard", "total_max_attempts": 2}, connect_timeout=5,
                    read_timeout=15, proxies={}, ignore_configured_endpoint_urls=True,
                    account_id_endpoint_mode="disabled")
    identity = session.client("sts", config=config, endpoint_url=f"https://sts.{region}.amazonaws.com").get_caller_identity()
    expected = rf"arn:aws:sts::{account}:assumed-role/{role_name}/[A-Za-z0-9+=,.@_-]{{2,64}}"
    if identity.get("Account") != account or not re.fullmatch(expected, identity.get("Arn", "")):
        raise ValueError("unexpected external dispatch recovery caller")
    endpoint = f"https://dynamodb.{region}.amazonaws.com"
    client = session.client("dynamodb", config=config, endpoint_url=endpoint)
    resource = session.resource("dynamodb", config=config, endpoint_url=endpoint)

    def factory(period):
        return DynamoRegistry("foodtech-ai-execution-registry-dev", period, resource=resource,
                              client=client, auth_table="foodtech-auth-sessions-dev")

    return factory(datetime.now(timezone.utc).strftime("%Y-%m")), factory, "foodtech-deletion-registry-dev"


def main():
    try:
        subject = os.environ["FOODTECH_EXTERNAL_DISPATCH_RECOVERY_SUBJECT"]
        request_id = os.environ["FOODTECH_EXTERNAL_DISPATCH_RECOVERY_REQUEST_ID"]
        execution = os.environ["FOODTECH_EXTERNAL_DISPATCH_RECOVERY_EXECUTION_ID"]
        period = os.environ["FOODTECH_EXTERNAL_DISPATCH_RECOVERY_PERIOD"]
        provider = os.environ["FOODTECH_EXTERNAL_DISPATCH_RECOVERY_PROVIDER"]
        page_size = int(os.getenv("FOODTECH_EXTERNAL_DISPATCH_RECOVERY_PAGE_SIZE", "20"))
        max_pages = int(os.getenv("FOODTECH_EXTERNAL_DISPATCH_RECOVERY_MAX_PAGES", "20"))
        seconds = int(os.getenv("FOODTECH_EXTERNAL_DISPATCH_RECOVERY_MAX_SECONDS", "120"))
        _validate_scope(subject, request_id)
        if (not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", execution) or not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", period)
                or provider not in {"openai", "google", "anthropic"}
                or not 1 <= page_size <= 100 or not 1 <= max_pages <= 100 or not 10 <= seconds <= 600):
            raise ValueError
    except (KeyError, ValueError):
        print("Explicit valid external dispatch recovery scope and bounds required.", file=sys.stderr)
        return 2

    def timeout(*_):
        raise TimeoutError("external dispatch recovery deadline")

    previous = signal.signal(signal.SIGALRM, timeout)
    signal.alarm(seconds)
    try:
        inventory, factory, registry = configured_worker()
        results = run_pass(inventory=inventory, registry_for=factory, deletion_registry_table=registry,
                           subject=subject, request_id=request_id, page_size=page_size, max_pages=max_pages,
                           target=(execution, period, provider))
    except Exception:
        print("External dispatch recovery stopped. Inspect the withdrawal request before retrying.", file=sys.stderr)
        return 1
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    print(json.dumps(results, sort_keys=True))
    return 0 if results["target_observed"] and results["finished_scan"] and not results["deferred"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
