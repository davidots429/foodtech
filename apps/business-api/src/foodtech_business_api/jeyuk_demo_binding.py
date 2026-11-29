"""Prebind a single development job to a checked-in synthetic Mock run."""

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
from uuid import NAMESPACE_URL, UUID, uuid5

import boto3
from boto3.dynamodb.conditions import Key
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from .auth_store import CUSTOMER_AUTH_TABLE
from .cooking_store import Conflict, DynamoCookingStore

PROFILE = "foodtech"
REGION = "ap-southeast-2"
COOKING_TABLE = "foodtech-cooking-jobs-dev"
DATA_TABLE = "foodtech-data-flow-dev"
FIXTURES = {
    "small": ("30eb066bcf422913b0ba208c1d6e1b53168e9f07744642a460123a181982c365", "1.8"),
    "medium": ("d433b887b6e655a0c9415813abcd085c0b1f265ffebbe72ce15c52fd47c03424", "12"),
    "large": ("d9d6dd9e1530511f021b082efd325f7329b5afa79eefa39f3dca784687cc35d6", "60"),
}
MOCK_DLL = "apps/mock-control/bin/Release/net10.0/MockControl.dll"
MAX_FIXTURE_BYTES = 4096


class BindingUnavailable(Exception):
    pass


@dataclass(frozen=True)
class BindingPlan:
    account_id: str
    subject: str
    job_id: str
    run_id: str
    start_at: str
    expected_version: int
    expected_epoch: int
    size: str = "small"

    def __post_init__(self):
        if not re.fullmatch(r"[0-9]{12}", self.account_id):
            raise ValueError("a reviewed 12-digit AWS account is required")
        if any(str(UUID(value)) != value for value in (self.subject, self.job_id, self.run_id)):
            raise ValueError("canonical UUIDs are required")
        if (self.size not in FIXTURES or type(self.expected_version) is not int or type(self.expected_epoch) is not int
                or not 1 <= self.expected_version < 2**63 - 1 or not 0 <= self.expected_epoch < 2**63
                or not re.fullmatch(r"[0-9]{4}(?:-[0-9]{2}){2}T[0-9]{2}(?::[0-9]{2}){2}Z", self.start_at)):
            raise ValueError("a supported size, valid versions, and an exact UTC start timestamp are required")
        datetime.strptime(self.start_at, "%Y-%m-%dT%H:%M:%SZ")

    @property
    def fixture_path(self):
        return f"fixtures/jeyuk-{self.size}-process-v1.json"

    @property
    def fixture_digest(self):
        return FIXTURES[self.size][0]

    @property
    def fixture_id(self):
        identity = f"foodtech:jeyuk-demo:{self.job_id}:{self.run_id}:{self.start_at}:{self.fixture_digest}"
        return f"jeyuk-{self.size}-demo-{uuid5(NAMESPACE_URL, identity)}"

    @property
    def job_key(self):
        return f"SCOPE#USER#{self.subject}#JOB#{self.job_id}"

    @property
    def stream_key(self):
        return f"JEYUK#{self.fixture_id}"

    @property
    def source_binding(self):
        return {"source_id": "synthetic-rest", "device_id": "mockprofile-110-a-001", "batch_id": self.fixture_id}


def _checked_fixture(root: Path, plan: BindingPlan) -> dict:
    raw = (root / plan.fixture_path).read_bytes()
    if hashlib.sha256(raw).hexdigest() != plan.fixture_digest:
        raise BindingUnavailable("the checked-in synthetic fixture digest changed")
    return {**json.loads(raw), "fixtureId": plan.fixture_id, "logicalStartAt": plan.start_at}


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate Mock fixture field")
    return fields


def _verify_prepared(path: Path, exact_fixture: dict) -> None:
    with path.open("rb") as source:
        raw = source.read(MAX_FIXTURE_BYTES + 1)
    if (len(raw) > MAX_FIXTURE_BYTES or json.dumps(json.loads(raw, object_pairs_hook=_unique_fields), sort_keys=True)
            != json.dumps(exact_fixture, sort_keys=True)):
        raise BindingUnavailable("prepared Mock input differs from this reviewed synthetic run")


def _prepare(root: Path, plan: BindingPlan, output: Path, exact_fixture: dict) -> None:
    subprocess.run(["dotnet", str(root / MOCK_DLL), "bind-jeyuk", "--fixture", str(root / plan.fixture_path),
                    "--output", str(output), "--fixture-id", plan.fixture_id, "--start-at", plan.start_at],
                   check=True, capture_output=True, timeout=30)
    _verify_prepared(output, exact_fixture)


def _verify_target(session, plan: BindingPlan, config: Config):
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


def _read_binding(client, plan: BindingPlan) -> tuple[dict, dict | None]:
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
            or job.get("owner_subject") != plan.subject or job.get("menu") != "JEYUK"
            or job.get("provenance") != "SYNTHETIC" or job.get("status") not in {"PENDING", "READY"}
            or job.get("actual_placed_at") is not None or job.get("equipment_profile") != f"jeyuk-{plan.size}"
            or job.get("jeyuk_size_profile") != plan.size.upper()
            or Decimal(str(job.get("actual_load_kg"))) != Decimal(FIXTURES[plan.size][1])):
        raise BindingUnavailable("job is not the expected owned synthetic job awaiting cooking for this fixture size and load")
    return job, reverse


def _bind(plan: BindingPlan, client, data_table, store) -> str:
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
                          uncollected_jeyuk_table=DATA_TABLE)
    except Conflict:
        raise BindingUnavailable("the atomic bind conflicted; inspect and replay the same plan only") from None
    return "BOUND"


def _apply(plan: BindingPlan) -> str:
    session = boto3.Session(profile_name=PROFILE, region_name=REGION)
    config = Config(connect_timeout=2, read_timeout=2, retries={"total_max_attempts": 1},
                    ignore_configured_endpoint_urls=True, account_id_endpoint_mode="disabled")
    client = _verify_target(session, plan, config)
    resource = session.resource("dynamodb", config=config)
    store = DynamoCookingStore(COOKING_TABLE, CUSTOMER_AUTH_TABLE, dynamodb_resource=resource, dynamodb_client=client)
    store.require_principal = True
    return _bind(plan, client, resource.Table(DATA_TABLE), store)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for destination in ("account-id", "subject", "job-id", "run-id", "start-at"):
        parser.add_argument("--" + destination, required=True)
    for destination in ("expected-version", "expected-epoch"):
        parser.add_argument("--" + destination, type=int, required=True)
    parser.add_argument("--size", choices=tuple(FIXTURES), default="small")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prepare-output", type=Path, metavar="NEW_FILE")
    mode.add_argument("--apply", type=Path, metavar="PREPARED_FILE")
    args = parser.parse_args()
    try:
        plan = BindingPlan(args.account_id, args.subject, args.job_id, args.run_id,
                           args.start_at, args.expected_version, args.expected_epoch, args.size)
        root = Path.cwd()
        expected = _checked_fixture(root, plan)
        state = "PREVIEW"
        if args.prepare_output:
            _prepare(root, plan, args.prepare_output, expected)
            state = "PREPARED"
        if args.apply:
            _verify_prepared(args.apply, expected)
            state = _apply(plan)
        print(json.dumps({"state": state, "job_id": plan.job_id, "fixture_id": plan.fixture_id,
                          "logical_start_at": plan.start_at, "fixture_sha256": plan.fixture_digest}))
        return 0
    except BindingUnavailable as error:
        print(str(error), file=sys.stderr)
    except (ValueError, KeyError, TypeError, ArithmeticError, OSError, BotoCoreError, ClientError, subprocess.SubprocessError):
        print("Jeyuk binding could not be confirmed; no Mock should be started without confirmed binding.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
