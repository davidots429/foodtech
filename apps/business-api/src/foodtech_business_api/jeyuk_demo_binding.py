"""Prebind a single development job to a checked-in synthetic Mock run."""

from dataclasses import dataclass
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from uuid import NAMESPACE_URL, uuid5

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from .auth_store import CUSTOMER_AUTH_TABLE
from .synthetic_demo_binding import (
    COOKING_TABLE, DATA_TABLE, MOCK_DLL, REGION, BindingUnavailable, OperatorBindingPlan,
    _apply, _bind, _verify_target, binding_arguments,
)

FIXTURES = {
    "small": ("30eb066bcf422913b0ba208c1d6e1b53168e9f07744642a460123a181982c365", "1.8"),
    "medium": ("d433b887b6e655a0c9415813abcd085c0b1f265ffebbe72ce15c52fd47c03424", "12"),
    "large": ("d9d6dd9e1530511f021b082efd325f7329b5afa79eefa39f3dca784687cc35d6", "60"),
}
MAX_FIXTURE_BYTES = 4096


@dataclass(frozen=True)
class BindingPlan(OperatorBindingPlan):
    size: str = "small"

    def __post_init__(self):
        super().__post_init__()
        if self.size not in FIXTURES:
            raise ValueError("a supported size is required")

    def check_job(self, job: dict) -> None:
        if (job.get("menu") != "JEYUK" or job.get("equipment_profile") != f"jeyuk-{self.size}"
                or job.get("jeyuk_size_profile") != self.size.upper()
                or Decimal(str(job.get("actual_load_kg"))) != Decimal(FIXTURES[self.size][1])):
            raise BindingUnavailable("job is not the expected owned synthetic job awaiting cooking for this fixture size and load")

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


def main() -> int:
    parser = binding_arguments(__doc__)
    parser.add_argument("--size", choices=tuple(FIXTURES), default="small")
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
