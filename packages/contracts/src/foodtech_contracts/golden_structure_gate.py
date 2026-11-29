"""Offline structural gate for synthetic recommendation outputs.

Run `python -m foodtech_contracts.golden_structure_gate DATASET.json RESPONSES.json`.

The UTF-8 dataset object contains:
* format: "golden-structure-dataset-v1"
* version: the reviewed dataset revision
* feature: "TONKATSU", "JEYUK", or "COMBI"
* schema_version: "synthetic-recommendation-output-v1" for Tonkatsu/Jeyuk or
  "synthetic-combi-recommendation-output-v1" for Combi
* prompt_version and prompt_sha256: revision and digest of the prompt artifact
* cases: an object mapping 1 to 256 synthetic case IDs to prompt-input digests
  for Tonkatsu/Jeyuk. Each Combi value instead contains input_sha256, menu
  ("RICE" or "MACKEREL"), rack_count (1 or 2), pan_count (1 to 10 per rack),
  and humidity_available (boolean, required true for rice).

The response object contains dataset_sha256 (over the exact dataset file bytes),
model_artifact_sha256, and responses (an object mapping the exact same IDs to
raw JSON response strings). Digests are lowercase SHA-256 hex strings. The
report fingerprints the supplied inputs. The Combi schema digest fingerprints
the canonical object mapping case IDs to per-case schema digests. Provenance
and full regression require separate evidence. Exit codes: 0 for structural
pass, 1 for structural failure, 2 for invalid inputs or incomplete coverage.
"""
import argparse
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import re
import sys

from jsonschema import Draft202012Validator

from .recommendation_output import (
    COMBI_SCHEMA_VERSION, SCHEMA_VERSION, combi_recommendation_schema, fixed_recommendation_schema,
    parse_recommendation_output,
)

_MAX_CASES = 256
_MAX_DOCUMENT_BYTES = 32 * 1024 * 1024
_LABEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,95}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_DATASET_FIELDS = {
    "format", "version", "feature", "schema_version", "prompt_version", "prompt_sha256", "cases",
}
_RESPONSE_FIELDS = {"dataset_sha256", "model_artifact_sha256", "responses"}
_COMBI_SCHEMA_FIELDS = {"menu", "rack_count", "pan_count", "humidity_available"}
_COMBI_CASE_FIELDS = {"input_sha256"} | _COMBI_SCHEMA_FIELDS


class GoldenInputError(ValueError):
    """The local inputs cannot support a structural result."""


def _digest(raw: bytes) -> str:
    return sha256(raw).hexdigest()


def _canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def _unique_object(pairs) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise GoldenInputError("duplicate JSON member")
        result[key] = value
    return result


def _load_object(raw: bytes, fields: set[str]) -> dict:
    if not raw or len(raw) > _MAX_DOCUMENT_BYTES:
        raise GoldenInputError("invalid document size")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        raise GoldenInputError("invalid JSON document") from None
    if not isinstance(value, dict) or set(value) != fields:
        raise GoldenInputError("unexpected document fields")
    return value


def _matches(pattern: re.Pattern, value) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _compile_schema(schema: dict) -> tuple[Draft202012Validator, str]:
    encoded = _canonical(schema)
    # Compare Decimal outputs to the exact JSON numeric bounds sent at runtime.
    return Draft202012Validator(json.loads(encoded, parse_float=Decimal)), _digest(encoded)


def _case_schemas(feature: str, cases: dict) -> tuple[dict[str, Draft202012Validator], str]:
    if feature != "COMBI":
        if any(not _matches(_SHA256, digest) for digest in cases.values()):
            raise GoldenInputError("invalid dataset cases")
        validator, digest = _compile_schema(fixed_recommendation_schema(feature))
        return dict.fromkeys(cases, validator), digest

    validators = {}
    digests = {}
    for case_id, case in cases.items():
        if (not isinstance(case, dict) or set(case) != _COMBI_CASE_FIELDS
                or not _matches(_SHA256, case["input_sha256"])):
            raise GoldenInputError("invalid combi dataset case")
        try:
            schema = combi_recommendation_schema(**{key: case[key] for key in _COMBI_SCHEMA_FIELDS})
        except ValueError:
            raise GoldenInputError("invalid combi dataset case") from None
        validators[case_id], digests[case_id] = _compile_schema(schema)
    return validators, _digest(_canonical(digests))


def evaluate(dataset_json: bytes, response_json: bytes) -> dict:
    """Check every expected case and return aggregate counts and digests."""
    dataset = _load_object(dataset_json, _DATASET_FIELDS)
    feature = dataset["feature"]
    if (dataset["format"] != "golden-structure-dataset-v1"
            or feature not in ("TONKATSU", "JEYUK", "COMBI")
            or dataset["schema_version"] != (COMBI_SCHEMA_VERSION if feature == "COMBI" else SCHEMA_VERSION)
            or not _matches(_LABEL, dataset["version"])
            or not _matches(_LABEL, dataset["prompt_version"])
            or not _matches(_SHA256, dataset["prompt_sha256"])):
        raise GoldenInputError("invalid dataset identity")
    cases = dataset["cases"]
    if (not isinstance(cases, dict) or not 1 <= len(cases) <= _MAX_CASES
            or any(not _matches(_LABEL, key) for key in cases)):
        raise GoldenInputError("invalid dataset cases")
    validators, schema_digest = _case_schemas(feature, cases)

    responses = _load_object(response_json, _RESPONSE_FIELDS)
    dataset_digest = _digest(dataset_json)
    if (responses["dataset_sha256"] != dataset_digest
            or not _matches(_SHA256, responses["model_artifact_sha256"])):
        raise GoldenInputError("invalid response artifact binding")
    raw_by_case = responses["responses"]
    if (not isinstance(raw_by_case, dict) or raw_by_case.keys() != cases.keys()
            or any(not isinstance(raw, str) for raw in raw_by_case.values())):
        raise GoldenInputError("invalid response coverage")

    response_hashes = {}
    malformed = 0
    schema_invalid = 0
    for case_id, raw in raw_by_case.items():
        try:
            response_hashes[case_id] = _digest(raw.encode("utf-8"))
        except UnicodeError:
            raise GoldenInputError("invalid response string encoding") from None
        try:
            parsed = parse_recommendation_output(raw)
        except (ValueError, RecursionError, ArithmeticError):
            malformed += 1
            continue
        if not validators[case_id].is_valid(parsed):
            schema_invalid += 1

    report = {
        "format": "golden-structure-result-v1",
        "structure_passed": malformed + schema_invalid == 0,
        "expected_count": len(cases),
        "schema_valid_count": len(cases) - malformed - schema_invalid,
        "malformed_count": malformed,
        "schema_invalid_count": schema_invalid,
        "dataset_sha256": dataset_digest,
        "schema_sha256": schema_digest,
        "prompt_sha256": dataset["prompt_sha256"],
        "model_artifact_sha256": responses["model_artifact_sha256"],
        "response_set_sha256": _digest(_canonical(response_hashes)),
    }
    report["report_sha256"] = _digest(_canonical(report))
    return report


def _read_document(path: Path) -> bytes:
    with path.open("rb") as handle:
        return handle.read(_MAX_DOCUMENT_BYTES + 1)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("dataset", type=Path)
    parser.add_argument("responses", type=Path)
    args = parser.parse_args(argv)
    try:
        report = evaluate(_read_document(args.dataset), _read_document(args.responses))
    except (OSError, GoldenInputError):
        print("Invalid Golden Dataset or response input.", file=sys.stderr)
        return 2
    print(_canonical(report).decode("ascii"))
    return 0 if report["structure_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
