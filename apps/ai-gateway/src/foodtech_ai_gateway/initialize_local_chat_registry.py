"""Read or atomically initialize the reviewed Sydney dev Ollama registry records."""

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import re
import sys

import boto3
from boto3.dynamodb.types import TypeDeserializer
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from .customer_chat_inference import MODEL
from .policy import Model, Tier
from .registry import DynamoRegistry, RegistryConflict, _key, _model_fields, _transaction_token

REGION = "ap-southeast-2"
TABLE = "foodtech-ai-execution-registry-dev"
PROVIDER = "ollama"
MAX_REVIEW_BYTES = 8192


@dataclass(frozen=True)
class ReviewedPlan:
    model_digest: str
    approval_reference: str
    approved_at: datetime
    project_usd: Decimal


def _no_duplicate_keys(pairs):
    result = dict(pairs)
    if len(pairs) != len(result):
        raise ValueError("duplicate review field")
    return result


def load_plan(path: Path, *, account: str, period: str, now: datetime) -> ReviewedPlan:
    with path.open("rb") as source:
        raw = source.read(MAX_REVIEW_BYTES + 1)
    if len(raw) > MAX_REVIEW_BYTES:
        raise ValueError("review file is too large")
    plan = json.loads(raw, object_pairs_hook=_no_duplicate_keys)
    if (type(plan) is not dict or set(plan) != {
        "account_id", "region", "registry_table", "utc_month", "model_id", "model_manifest_digest",
        "approval_reference", "approved_at", "regression_passed", "usage_entitlement_confirmed",
        "project_accounting_allowance_usd",
    } or any(type(plan[name]) is not str for name in plan if name not in {
        "regression_passed", "usage_entitlement_confirmed",
    }) or (plan["account_id"], plan["region"], plan["registry_table"], plan["utc_month"], plan["model_id"]) != (
        account, REGION, TABLE, period, MODEL,
    ) or plan["regression_passed"] is not True or plan["usage_entitlement_confirmed"] is not True):
        raise ValueError("review must attest the exact account, month, model, regression and entitlement")
    digest = plan["model_manifest_digest"]
    reference = plan["approval_reference"]
    stamp = plan["approved_at"]
    amount = plan["project_accounting_allowance_usd"]
    if (not re.fullmatch(r"sha256:[a-f0-9]{64}", digest)
            or not re.fullmatch(r"review-sha256:[a-f0-9]{64}", reference)
            or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", stamp)
            or len(amount) > 37 or not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:[.][0-9]+)?", amount)):
        raise ValueError("reviewed digest, approval and project allowance are required")
    approval = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    if approval > now:
        raise ValueError("approval is not yet effective")
    return ReviewedPlan(digest, reference, approval, Decimal(amount))


def configured_registry(*, account: str, period: str) -> DynamoRegistry:
    options = Config(retries={"mode": "standard", "total_max_attempts": 1}, connect_timeout=4, read_timeout=7,
                     proxies={}, ignore_configured_endpoint_urls=True, account_id_endpoint_mode="disabled")
    session = boto3.Session(profile_name="foodtech", region_name=REGION)
    sts = session.client("sts", config=options, endpoint_url=f"https://sts.{REGION}.amazonaws.com")
    if sts.get_caller_identity().get("Account") != account:
        raise ValueError("reviewed AWS account differs")
    endpoint = f"https://dynamodb.{REGION}.amazonaws.com"
    return DynamoRegistry(TABLE, period,
        resource=session.resource("dynamodb", config=options, endpoint_url=endpoint),
        client=session.client("dynamodb", config=options, endpoint_url=endpoint))


def _snapshot(registry, keys):
    response = registry.client.transact_get_items(TransactItems=[
        {"Get": {"TableName": TABLE, "Key": registry._av(key)}} for key in keys
    ])
    rows = response.get("Responses")
    if type(rows) is not list or len(rows) != len(keys):
        raise RegistryConflict("unexpected registry snapshot")
    decoder = TypeDeserializer()
    result = []
    for key, row in zip(keys, rows, strict=True):
        if type(row) is not dict or ("Item" in row and not row["Item"]):
            raise RegistryConflict("unexpected registry item status")
        if "Item" not in row:
            result.append(None)
            continue
        item = {name: decoder.deserialize(value) for name, value in row["Item"].items()}
        version = item.get("version")
        if (any(item.get(name) != value for name, value in key.items())
                or type(version) not in (Decimal, int) or not 1 <= version < 2**63
                or version != int(version)):
            raise RegistryConflict("unexpected registry item identity or version")
        result.append(item)
    return result


def _model_compatible(item, now, plan):
    if (item.get("model_id") != MODEL or item.get("provider") != PROVIDER
            or item.get("tier") != Tier.TIER_3.value or item.get("state") != "ACTIVE"
            or item.get("local") is not True or item.get("regression_passed") is not True
            or item.get("custom", False) is not False):
        return False
    try:
        approved = datetime.fromisoformat(item["approved_at"])
        activated = datetime.fromisoformat(item["activated_at"])
        if not approved.tzinfo or not activated.tzinfo or not approved <= activated <= now:
            return False
    except (KeyError, TypeError, ValueError):
        return False
    return (plan is None or (item.get("model_manifest_digest") == plan.model_digest
                            and item.get("approval_reference") == plan.approval_reference
                            and approved == plan.approved_at))


def _limit_compatible(item, period, *, provider=False):
    amount = item.get("remaining_usd")
    return (item.get("period") == period and type(amount) in (int, Decimal)
            and Decimal(amount).is_finite() and amount >= 0 and (not provider or amount == 0))


def initialize(registry: DynamoRegistry, *, apply: bool, plan: ReviewedPlan | None, clock):
    now = clock()
    period = registry.period
    if registry.table_name != TABLE or period != now.strftime("%Y-%m") or (apply and plan is None):
        raise ValueError("the reviewed current Sydney development registry and plan are required")
    keys = (
        _key("MODEL", MODEL), _key("LIMIT", registry._limit_id("PROVIDER", PROVIDER)),
        _key("LIMIT", registry._limit_id("PROJECT", "GLOBAL")),
    )
    model, provider, project = _snapshot(registry, keys)
    if ((model is not None and not _model_compatible(model, now, plan))
            or (provider is not None and not _limit_compatible(provider, period, provider=True))
            or (project is not None and not _limit_compatible(project, period))):
        raise RegistryConflict("existing model or limit state is incompatible with this initialization")
    if (provider is None) != (project is None) or (provider is not None and model is None):
        raise RegistryConflict("partial registry initialization requires manual reconciliation")
    if provider is not None:
        return "PRESENT_UNCHANGED"
    if not apply:
        return "ALL_ABSENT" if model is None else "MONTH_ABSENT"

    def put(key, fields):
        return {"Put": {"TableName": TABLE, "Item": registry._av({**key, **fields, "version": 1}),
                        "ConditionExpression": "attribute_not_exists(pk)", "ReturnValuesOnConditionCheckFailure": "NONE"}}

    if model is None:
        metadata = _model_fields(Model(MODEL, PROVIDER, Tier.TIER_3, "ACTIVE", True, True, plan.approved_at, now))
        action = put(keys[0], {**metadata, "model_manifest_digest": plan.model_digest,
                              "approval_reference": plan.approval_reference})
    else:
        action = {"ConditionCheck": {"TableName": TABLE, "Key": registry._av(keys[0]),
            "ConditionExpression": "#version = :version AND #state = :active AND model_manifest_digest = :digest "
                                   "AND approval_reference = :reference",
            "ExpressionAttributeNames": {"#version": "version", "#state": "state"},
            "ExpressionAttributeValues": registry._av({
                ":version": model["version"], ":active": "ACTIVE", ":digest": plan.model_digest,
                ":reference": plan.approval_reference,
            }), "ReturnValuesOnConditionCheckFailure": "NONE"}}
    actions = [action, put(keys[1], {"remaining_usd": Decimal("0"), "period": period}),
               put(keys[2], {"remaining_usd": plan.project_usd, "period": period})]
    if clock().strftime("%Y-%m") != period:
        raise ValueError("UTC month changed before initialization")
    try:
        registry.client.transact_write_items(TransactItems=actions,
            ClientRequestToken=_transaction_token(TABLE, "initialize-local-chat", period, actions))
    except registry.client.exceptions.TransactionCanceledException as error:
        raise RegistryConflict("registry state changed during initialization") from error
    return "INITIALIZED"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account-id", required=True)
    parser.add_argument("--utc-month", required=True)
    parser.add_argument("--review-file", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    clock = lambda: datetime.now(timezone.utc)
    now = clock()
    try:
        if (not re.fullmatch(r"[0-9]{12}", args.account_id) or args.utc_month != now.strftime("%Y-%m")
                or (args.apply and args.review_file is None)):
            raise ValueError("explicit account, current UTC month and review are required")
        plan = load_plan(args.review_file, account=args.account_id, period=args.utc_month, now=now) if args.review_file else None
        registry = configured_registry(account=args.account_id, period=args.utc_month)
        status = initialize(registry, apply=args.apply, plan=plan, clock=clock)
    except RegistryConflict as error:
        # Errors raised here have fixed messages with no customer or approval data.
        print(str(error), file=sys.stderr)
        return 1
    except (BotoCoreError, ClientError):
        print("AWS operation was not confirmed. Run read-only preflight before any subsequent apply.", file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, KeyError, RecursionError, ArithmeticError):
        print("Registry initialization input or existing state is invalid.", file=sys.stderr)
        return 2
    print(json.dumps({"status": status, "utc_month": args.utc_month, "mode": "apply" if args.apply else "preflight"}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
