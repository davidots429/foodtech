"""Shared persistence guard for private synthetic demo binding commands."""

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import re
from pathlib import Path
from uuid import UUID

import boto3
from boto3.dynamodb.conditions import Key
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.config import Config

from .auth_store import CUSTOMER_AUTH_TABLE
from .cooking_store import Conflict, DynamoCookingStore

PROFILE = "foodtech"
REGION = "ap-southeast-2"
COOKING_TABLE = "foodtech-cooking-jobs-dev"
DATA_TABLE = "foodtech-data-flow-dev"
MOCK_DLL = "apps/mock-control/bin/Release/net10.0/MockControl.dll"


class BindingUnavailable(Exception):
    pass


@dataclass(frozen=True)
class OperatorBindingPlan:
    account_id: str
    subject: str
    job_id: str
    run_id: str
    start_at: str
    expected_version: int
    expected_epoch: int

    def __post_init__(self):
        if not re.fullmatch(r"[0-9]{12}", self.account_id):
            raise ValueError("a reviewed 12-digit AWS account is required")
        if any(str(UUID(value)) != value for value in (self.subject, self.job_id, self.run_id)):
            raise ValueError("canonical UUIDs are required")
        if (type(self.expected_version) is not int or type(self.expected_epoch) is not int
                or not 1 <= self.expected_version < 2**63 - 1 or not 0 <= self.expected_epoch < 2**63
                or not re.fullmatch(r"[0-9]{4}(?:-[0-9]{2}){2}T[0-9]{2}(?::[0-9]{2}){2}Z", self.start_at)):
            raise ValueError("valid versions, and an exact UTC start timestamp are required")
        datetime.strptime(self.start_at, "%Y-%m-%dT%H:%M:%SZ")

    @property
    def job_key(self):
        return f"SCOPE#USER#{self.subject}#JOB#{self.job_id}"



def _verify_target(session, plan: OperatorBindingPlan, config: Config):
    identity = session.client("sts", config=config).get_caller_identity()
    account = plan.account_id
    if identity.get("Account") != account or not re.match(rf"^arn:aws:(iam|sts)::{account}:", identity.get("Arn", "")):
        raise BindingUnavailable("AWS caller does not match the reviewed development account")
    client = session.client("dynamodb", config=config)
    for name, sort_key in ((CUSTOMER_AUTH_TABLE, False), (COOKING_TABLE, True), (DATA_TABLE, True)):
        table = client.describe_table(TableName=name)["Table"]
        keys = {"pk": "HASH", **({"sk": "RANGE"} if sort_key else {})}
        if (table.get("TableArn") != f"arn:aws:dynamodb:{REGION}:{account}:table/{name}"
                or table.get("TableStatus") != "ACTIVE"
                or {field["AttributeName"]: field["KeyType"] for field in table["KeySchema"]} != keys):
            raise BindingUnavailable("an expected development table did not match its active identity and keys")
    return client


def _read_binding(client, plan: OperatorBindingPlan) -> tuple[dict, dict | None]:
    serializer = TypeSerializer()
    result = client.transact_get_items(TransactItems=[{"Get": {
        "TableName": CUSTOMER_AUTH_TABLE, "Key": {"pk": serializer.serialize(f"USER#{plan.subject}")},
        "ProjectionExpression": "pk, #epoch, suspended, deletion_lock_request",
        "ExpressionAttributeNames": {"#epoch": "epoch"},
    }}, {"Get": {"TableName": COOKING_TABLE, "Key": {"pk": serializer.serialize(plan.job_key), "sk": {"S": "META"}}}},
        {"Get": {"TableName": COOKING_TABLE, "Key": {"pk": serializer.serialize(plan.stream_key), "sk": {"S": "BINDING"}}}}])
    decode = TypeDeserializer().deserialize
    owner, job, reverse = [({name: decode(value) for name, value in entry["Item"].items()}
                            if "Item" in entry else None) for entry in result["Responses"]]
    if (not owner or owner.get("pk") != f"USER#{plan.subject}" or type(owner.get("epoch")) is not Decimal
            or owner["epoch"] != plan.expected_epoch or owner.get("suspended", False) is not False
            or "deletion_lock_request" in owner):
        raise BindingUnavailable("the enrolled owner epoch is unavailable or no longer current")
    if (not job or job.get("pk") != plan.job_key or job.get("sk") != "META" or job.get("job_id") != plan.job_id
            or job.get("owner_subject") != plan.subject or job.get("provenance") != "SYNTHETIC"
            or job.get("status") not in {"PENDING", "READY"} or job.get("actual_placed_at") is not None):
        raise BindingUnavailable("job is not the expected owned synthetic job awaiting cooking")
    plan.check_job(job)
    return job, reverse


def _bind(plan: OperatorBindingPlan, client, data_table, store) -> str:
    job, reverse = _read_binding(client, plan)
    version = job.get("version")
    if type(version) is not Decimal:
        raise BindingUnavailable("job version is missing or invalid")
    replay = (version == plan.expected_version + 1 and job.get("source_binding") == plan.source_binding
              and reverse == {"pk": plan.stream_key, "sk": "BINDING", "job_pk": plan.job_key, "job_id": plan.job_id})
    if not replay and (version != plan.expected_version or job.get("source_binding") is not None or reverse is not None):
        raise BindingUnavailable("job version or existing binding conflicts with this run")
    if data_table.query(KeyConditionExpression=Key("pk").eq(plan.stream_key),
                        Limit=1, ConsistentRead=True, Select="COUNT")["Count"]:
        raise BindingUnavailable("this synthetic stream already has collection data")
    if replay:
        return "ALREADY_BOUND"
    meta = {key: value for key, value in job.items() if key not in {"pk", "sk"}}
    meta.update(source_binding=plan.source_binding, version=plan.expected_version + 1,
                updated_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))
    try:
        store.bind_stream(plan.job_key, plan.expected_version, meta, plan.stream_key, plan.expected_epoch,
                          uncollected_source_table=DATA_TABLE)
    except Conflict:
        raise BindingUnavailable("the atomic bind conflicted; inspect and replay the same plan only") from None
    return "BOUND"


def _apply(plan: OperatorBindingPlan) -> str:
    session = boto3.Session(profile_name=PROFILE, region_name=REGION)
    config = Config(connect_timeout=2, read_timeout=2, retries={"total_max_attempts": 1},
                    ignore_configured_endpoint_urls=True, account_id_endpoint_mode="disabled")
    client = _verify_target(session, plan, config)
    resource = session.resource("dynamodb", config=config)
    store = DynamoCookingStore(COOKING_TABLE, CUSTOMER_AUTH_TABLE, dynamodb_resource=resource, dynamodb_client=client)
    store.require_principal = True
    return _bind(plan, client, resource.Table(DATA_TABLE), store)


def binding_arguments(description: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=description)
    for destination in ("account-id", "subject", "job-id", "run-id", "start-at"):
        parser.add_argument("--" + destination, required=True)
    for destination in ("expected-version", "expected-epoch"):
        parser.add_argument("--" + destination, type=int, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prepare-output", type=Path, metavar="NEW_FILE")
    mode.add_argument("--apply", type=Path, metavar="PREPARED_FILE")
    return parser
