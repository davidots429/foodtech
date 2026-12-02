"""Shared reviewed-plan initialization for private TLS stores."""

import json
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from botocore.exceptions import ClientError, ConnectionClosedError, ConnectTimeoutError, EndpointConnectionError, ReadTimeoutError

from private_rest_initialize import (
    ACCOUNT, REGION, Arguments, InitializationDeadline, VerifiedOperator, deadline, read_value,
    verify_operator_environment, verify_store, write_value,
)
from tonkatsu_trial_tls_initialize import _expected_policy, _verify_stack

_KEY_ID = r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}"
RETRYABLE_CODES = {"InternalServiceError", "ServiceUnavailable", "ThrottlingException", "RequestTimeout"}


@dataclass(frozen=True)
class Pair:
    stack: str
    stores: tuple[tuple[str, str, str], ...]
    candidate_prefix: str
    generate: Callable[[], tuple[dict[str, str], ...]]
    verify: Callable[..., dict]
    policy_factory: Callable[..., dict] = _expected_policy


@dataclass(frozen=True)
class Destination:
    role: str
    prefix: str
    name: str
    arn: str
    key: str


def reviewed_plan(document, pair):
    if type(document) is not dict or set(document) != {"request_id", "template_sha256", "stores"}:
        raise ValueError("unexpected reviewed fields")
    token, digest, rows = document["request_id"], document["template_sha256"], document["stores"]
    version = UUID(token)
    if version.version != 4 or str(version) != token:
        raise ValueError("reviewed request UUID required")
    if not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest):
        raise ValueError("reviewed template hash required")
    if type(rows) is not dict or set(rows) != {role for role, _, _ in pair.stores}:
        raise ValueError("all reviewed TLS destinations required")
    stores = []
    for role, prefix, name in pair.stores:
        row = rows[role]
        if (type(row) is not dict or set(row) != {"arn", "key"}
                or not isinstance(row["arn"], str) or not isinstance(row["key"], str)
                or not re.fullmatch(fr"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:{name}-[A-Za-z0-9]{{6}}", row["arn"])
                or not re.fullmatch(fr"arn:aws:kms:{REGION}:{ACCOUNT}:key/{_KEY_ID}", row["key"])):
            raise ValueError("unexpected TLS storage reference")
        stores.append(Destination(role, prefix, name, row["arn"], row["key"]))
    if len({store.key for store in stores}) != len(stores):
        raise ValueError("separate storage keys required")
    return stores


def initialize(sdk, plan, progress, pair, *, apply=False):
    stores = reviewed_plan(plan, pair)
    cf, kms, sm = (sdk.client(name) for name in ("cloudformation", "kms", "secretsmanager"))
    token = plan["request_id"]
    candidate = pair.candidate_prefix + token
    stages = ("AWSCURRENT", candidate)
    progress["phase"] = "stack_metadata"
    _verify_stack(cf, pair.stack, plan["template_sha256"], stores)

    def exists(target):
        if sm.get_resource_policy(SecretId=target.arn).get("ResourcePolicy"):
            raise ValueError("unexpected TLS resource policy")
        return verify_store(sm, kms, target, token, progress,
                            policy_factory=pair.policy_factory, required_stages=stages)

    progress["phase"] = "store_metadata"
    existing = [exists(target) for target in stores]
    if not apply:
        return {"mode": "inspect", "request_id": token, "matching_versions": sum(existing),
                "values_read": False}
    if any(existing) and not all(existing):
        raise ValueError("partial TLS registration requires separate reconciliation")

    def put(target, value):
        for attempt in range(2):
            if exists(target):
                if attempt == 0 or read_value(sm, target, token, required_stages=stages) != value:
                    raise ValueError("concurrent TLS registration differs")
                return
            try:
                write_value(sm, target, token, value, progress, candidate_stage=candidate)
                return
            except ClientError as error:
                if attempt or error.response.get("Error", {}).get("Code") not in RETRYABLE_CODES:
                    raise
            except (ConnectionClosedError, ConnectTimeoutError, EndpointConnectionError, ReadTimeoutError):
                if attempt:
                    raise

    expected = None
    if not all(existing):
        progress["phase"] = "generate"
        expected = pair.generate()
        pair.verify(*expected)
        for store, value in zip(stores, expected, strict=True):
            progress["phase"] = "write_" + store.role
            put(store, value)

    progress["phase"] = "readback"
    if not all(exists(target) for target in stores):
        raise ValueError("missing exact TLS versions")
    actual = tuple(read_value(sm, target, token, required_stages=stages) for target in stores)
    if expected is not None and actual != expected:
        raise ValueError("stored TLS bundles differ")
    return {"mode": "verified", "request_id": token, "recovered_existing": all(existing),
            **pair.verify(*actual)}


def run_cli(pair, argv, *, description):
    try:
        parser = Arguments(description=description)
        parser.add_argument("--reviewed-plan", type=Path, required=True)
        parser.add_argument("--apply", action="store_true")
        options = parser.parse_args(argv)
        verify_operator_environment()
        plan = json.loads(options.reviewed_plan.read_text())
        reviewed_plan(plan, pair)
    except Exception:
        print("A valid reviewed TLS initialization plan is required.", file=sys.stderr)
        return 2
    progress = {"phase": "identity", "attempted_secret_writes": 0, "acknowledged_secret_writes": 0,
                "observed_secret_versions": 0}
    try:
        with deadline(120):
            result = initialize(VerifiedOperator(), plan, progress, pair, apply=options.apply)
    except (InitializationDeadline, KeyboardInterrupt, Exception) as error:
        print(json.dumps({"status": "not_verified", "failure_type": type(error).__name__, **progress,
                          "request_id": plan["request_id"],
                          "reconciliation_required": bool(progress["attempted_secret_writes"]
                                                          or progress["observed_secret_versions"])}),
              file=sys.stderr)
        return 130 if isinstance(error, KeyboardInterrupt) else 1
    print(json.dumps(result, sort_keys=True))
    return 0
