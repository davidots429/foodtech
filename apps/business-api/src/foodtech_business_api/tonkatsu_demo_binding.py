"""Prebind a reviewed synthetic Tonkatsu v2 job to the normal C# Mock run."""

from dataclasses import dataclass
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import NAMESPACE_URL, uuid5

from botocore.exceptions import BotoCoreError, ClientError
from foodtech_contracts import stream_binding_key
from foodtech_contracts.tonkatsu_batch import batch

from .synthetic_demo_binding import (
    MOCK_DLL, BindingUnavailable, OperatorBindingPlan, _apply, binding_arguments,
)

FIXTURE_PATH = "fixtures/tonkatsu-cooking-normal-v1.json"
FIXTURE_DIGEST = "bd7ffef03c3fc467576aba40dedbdbc9cbdafad57a6b29fd79319b253feb7e74"
NORMAL_BATCH = batch("STANDARD", [160] * 4, "PARTIAL")
RECIPE_VERSION = "synthetic-tonkatsu-baseline-v1"
MAX_OUTPUT_BYTES = 128 * 1024


@dataclass(frozen=True)
class BindingPlan(OperatorBindingPlan):
    @property
    def fixture_id(self):
        identity = f"foodtech:tonkatsu-demo:{self.job_id}:{self.run_id}:{self.start_at}:{FIXTURE_DIGEST}"
        return f"batch-a-tonkatsu-demo-{uuid5(NAMESPACE_URL, identity)}"

    @property
    def stream_key(self):
        return stream_binding_key(**self.source_binding)

    @property
    def source_binding(self):
        return {"source_id": "synthetic-rest", "device_id": "mockprofile-100-a-001", "batch_id": self.fixture_id}

    def check_job(self, job: dict) -> None:
        if (job.get("menu") != "TONKATSU" or job.get("equipment_profile") != "synthetic-fryer-approved-v2"
                or job.get("thickness_profile") != "STANDARD"
                or Decimal(str(job.get("thickness_cm"))) != Decimal("1.25")
                or job.get("planned_portions") != 4 or job.get("tonkatsu_batch") != NORMAL_BATCH
                or type(job.get("tonkatsu_batch_version")) is not Decimal
                or job["tonkatsu_batch_version"] != job["tonkatsu_batch_version"].to_integral_value()
                or job["tonkatsu_batch_version"] < 1 or job.get("recipe_version") != RECIPE_VERSION):
            raise BindingUnavailable("job does not match the reviewed normal Tonkatsu v2 batch")


def _fixture(root: Path, plan: BindingPlan) -> dict:
    raw = (root / FIXTURE_PATH).read_bytes()
    if hashlib.sha256(raw).hexdigest() != FIXTURE_DIGEST:
        raise BindingUnavailable("the checked-in synthetic fixture digest changed")
    return {**json.loads(raw), "fixtureId": plan.fixture_id, "logicalStartAt": plan.start_at}


def _generate(root: Path, fixture: dict, output: Path) -> None:
    with TemporaryDirectory(prefix="foodtech-tonkatsu-demo-") as temporary:
        source = Path(temporary) / "source.json"
        source.write_text(json.dumps(fixture), encoding="utf-8")
        subprocess.run(["dotnet", str(root / MOCK_DLL), "simulate-tonkatsu-cooking", "--fixture", str(source),
                        "--output", str(output)], check=True, capture_output=True, timeout=30)


def _bounded_bytes(path: Path) -> bytes:
    with path.open("rb") as file:
        raw = file.read(MAX_OUTPUT_BYTES + 1)
    if not raw or len(raw) > MAX_OUTPUT_BYTES:
        raise BindingUnavailable("prepared Mock output has an invalid size")
    return raw


def _verify_prepared(root: Path, fixture: dict, prepared: Path) -> None:
    actual = _bounded_bytes(prepared)
    with TemporaryDirectory(prefix="foodtech-tonkatsu-check-") as temporary:
        expected = Path(temporary) / "expected.json"
        _generate(root, fixture, expected)
        if actual != _bounded_bytes(expected):
            raise BindingUnavailable("prepared Mock output differs from this reviewed synthetic run")


def main() -> int:
    args = binding_arguments(__doc__).parse_args()
    try:
        plan = BindingPlan(args.account_id, args.subject, args.job_id, args.run_id,
                           args.start_at, args.expected_version, args.expected_epoch)
        root = Path.cwd()
        fixture = _fixture(root, plan)
        if args.prepare_output:
            _generate(root, fixture, args.prepare_output)
            state = "PREPARED"
        elif args.apply:
            _verify_prepared(root, fixture, args.apply)
            state = _apply(plan)
        else:
            state = "PREVIEW"
        print(json.dumps({"state": state, "job_id": plan.job_id, "fixture_id": plan.fixture_id,
                          "logical_start_at": plan.start_at, "fixture_sha256": FIXTURE_DIGEST}))
        return 0
    except BindingUnavailable as error:
        print(str(error), file=sys.stderr)
    except (ValueError, KeyError, TypeError, ArithmeticError, OSError, BotoCoreError, ClientError, subprocess.SubprocessError):
        print("Tonkatsu binding could not be confirmed; no Mock should be started without confirmed binding.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
