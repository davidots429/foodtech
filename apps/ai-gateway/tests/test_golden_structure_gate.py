from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from hashlib import sha256
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from foodtech_ai_gateway.recommendation_generation import generate_candidate
from foodtech_contracts.golden_structure_gate import GoldenInputError, evaluate, main
from foodtech_contracts.recommendation_guard import Evidence
from foodtech_contracts.recommendation_output import COMBI_SCHEMA_VERSION, MAX_OUTPUT_BYTES, SCHEMA_VERSION
from test_combi_recommendation import baseline, proposed


_TONKATSU = '{"temperature_c":170.25,"duration_seconds":300}'
_JEYUK = ('{"temperature_c":200,"rpm":15,"duration_seconds":480,"load_kg":1.8,'
          '"vegetable_interval_seconds":60,"sauce_interval_seconds":60}')


def _json(value) -> bytes:
    return json.dumps(value).encode("utf-8")


def _inputs(feature="TONKATSU", **changes):
    manifest = {
        "format": "golden-structure-dataset-v1",
        "version": "synthetic-2026-11",
        "feature": feature,
        "schema_version": SCHEMA_VERSION,
        "prompt_version": "prompt-v1",
        "prompt_sha256": "a" * 64,
        "cases": {"synthetic-001": "b" * 64, "synthetic-002": "c" * 64},
    } | changes
    dataset = _json(manifest)
    candidate = _TONKATSU if feature == "TONKATSU" else _JEYUK
    captures = {
        "dataset_sha256": sha256(dataset).hexdigest(),
        "model_artifact_sha256": "d" * 64,
        "responses": {case: candidate for case in manifest["cases"]},
    }
    return dataset, captures


def _combi_inputs():
    layouts = {
        "rice": ("RICE", False, True, 1, 1),
        "mackerel-humid": ("MACKEREL", False, True, 1, 1),
        "mackerel-dry": ("MACKEREL", True, False, 2, 2),
    }
    cases = {
        case_id: {"input_sha256": "b" * 64, "menu": menu, "humidity_available": humid,
                  "rack_count": racks, "pan_count": pans}
        for case_id, (menu, _, humid, racks, pans) in layouts.items()
    }
    dataset, captures = _inputs("COMBI", schema_version=COMBI_SCHEMA_VERSION, cases=cases)
    captures["responses"] = {
        case_id: json.dumps(proposed(menu, large, **(
            {"transition_duration_seconds": 30 if humid else 180} if menu == "MACKEREL" else {}
        )))
        for case_id, (menu, large, humid, _, _) in layouts.items()
    }
    return dataset, captures


class GoldenStructureGateTests(unittest.TestCase):
    def test_full_coverage_passes_for_both_canonical_fixed_schemas(self):
        schema_digests = []
        for feature in ("TONKATSU", "JEYUK"):
            dataset, captures = _inputs(feature)
            result = evaluate(dataset, _json(captures))
            self.assertTrue(result["structure_passed"])
            self.assertEqual(result["expected_count"], 2)
            self.assertEqual(result["schema_valid_count"], 2)
            self.assertEqual(result["malformed_count"], 0)
            self.assertEqual(result["schema_invalid_count"], 0)
            self.assertNotIn("regression_passed", result)
            schema_digests.append(result["schema_sha256"])
        self.assertNotEqual(*schema_digests)

    def test_missing_extra_duplicate_and_empty_inputs_cannot_return_a_pass(self):
        dataset, captures = _inputs()
        duplicate_dataset = dataset.replace(
            b'"synthetic-001":', b'"synthetic-001": null, "synthetic-001":', 1
        )
        duplicate_captures = _json(captures).replace(
            b'"synthetic-001":', b'"synthetic-001": null, "synthetic-001":', 1
        )
        empty_dataset, empty_captures = _inputs(cases={})
        cases = (
            (dataset, _json(captures | {"responses": {}})),
            (dataset, _json(captures | {"responses": {"synthetic-001": _TONKATSU}})),
            (dataset, _json(captures | {"responses": captures["responses"] | {"extra-case": _TONKATSU}})),
            (dataset, _json(captures | {"responses": captures["responses"] | {"synthetic-001": {}}})),
            (duplicate_dataset, _json(captures)),
            (dataset, duplicate_captures),
            (empty_dataset, _json(empty_captures)),
            (dataset, b""),
            (dataset, b'{"broken":'),
        )
        for dataset_input, capture_input in cases:
            with self.subTest(dataset_size=len(dataset_input), capture_size=len(capture_input)):
                with self.assertRaises(GoldenInputError):
                    evaluate(dataset_input, capture_input)

    def test_one_bad_raw_response_blocks_structural_pass_and_counts_failure(self):
        cases = (
            ('{"temperature_c":170,', "malformed_count"),
            ('{"temperature_c":170,"temperature_c":175,"duration_seconds":300}', "malformed_count"),
            ('{"temperature_c":NaN,"duration_seconds":300}', "malformed_count"),
            ('{"temperature_c":1e99999999999999999999,"duration_seconds":300}', "malformed_count"),
            ("[]", "malformed_count"),
            (" " * MAX_OUTPUT_BYTES + _TONKATSU, "malformed_count"),
            ("{}", "schema_invalid_count"),
            ('{"temperature_c":170,"duration_seconds":300,"extra":1}', "schema_invalid_count"),
            ('{"temperature_c":170,"duration_seconds":300.0}', "schema_invalid_count"),
            ('{"temperature_c":170,"duration_seconds":true}', "schema_invalid_count"),
            ('{"temperature_c":"170","duration_seconds":300}', "schema_invalid_count"),
        )
        dataset, captures = _inputs()
        for raw, counter in cases:
            with self.subTest(counter=counter, diagnostic=raw[:70]):
                responses = captures | {"responses": captures["responses"] | {"synthetic-002": raw}}
                result = evaluate(dataset, _json(responses))
                self.assertFalse(result["structure_passed"])
                self.assertEqual(result["schema_valid_count"], 1)
                self.assertEqual(result[counter], 1)

    def test_report_binds_input_digests_and_case_content_without_exposing_them(self):
        dataset, captures = _inputs()
        original = evaluate(dataset, _json(captures))
        reversed_captures = captures | {"responses": dict(reversed(list(captures["responses"].items())))}
        self.assertEqual(original, evaluate(dataset, _json(reversed_captures)))
        altered_response = captures | {"responses": captures["responses"] | {"synthetic-002": _TONKATSU + "\n"}}
        altered_model = captures | {"model_artifact_sha256": "e" * 64}
        self.assertNotEqual(original["report_sha256"], evaluate(dataset, _json(altered_model))["report_sha256"])
        contents = evaluate(dataset, _json(altered_response))
        self.assertNotEqual(original["response_set_sha256"], contents["response_set_sha256"])
        self.assertNotIn("synthetic-001", str(contents))
        self.assertNotIn("temperature_c", str(contents))
        new_dataset, new_captures = _inputs(prompt_version="prompt-v2", prompt_sha256="f" * 64)
        with self.assertRaises(GoldenInputError):
            evaluate(new_dataset, _json(captures))
        new_report = evaluate(new_dataset, _json(new_captures))
        self.assertNotEqual(new_report["dataset_sha256"], original["dataset_sha256"])
        self.assertNotEqual(new_report["prompt_sha256"], original["prompt_sha256"])

    def test_schema_success_alone_does_not_claim_semantic_or_safety_success(self):
        dataset, captures = _inputs()
        raw = '{"temperature_c":900,"duration_seconds":-1}'
        captured = captures | {"responses": captures["responses"] | {"synthetic-001": raw}}
        result = evaluate(dataset, _json(captured))
        self.assertTrue(result["structure_passed"])
        self.assertNotIn("safety_passed", result)
        self.assertNotIn("approval", result)

    def test_cli_emits_sanitized_content_and_exit_codes(self):
        dataset, captures = _inputs()
        with TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "manifest.json"
            responses = Path(tmp) / "responses.json"
            manifest.write_bytes(dataset)
            args = [str(manifest), str(responses)]
            variants = (
                (0, _json(captures)),
                (1, _json(captures | {"responses": captures["responses"] | {"synthetic-001": "raw-marker"}})),
                (2, b'{"raw-marker":'),
            )
            for expected_code, body in variants:
                responses.write_bytes(body)
                with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(main(args), expected_code)
                self.assertNotIn("raw-marker", output.getvalue() + errors.getvalue())
                if expected_code == 2:
                    self.assertEqual(output.getvalue(), "")
                    self.assertIn("Invalid Golden Dataset", errors.getvalue())
                else:
                    self.assertEqual(json.loads(output.getvalue())["structure_passed"], expected_code == 0)
                    self.assertEqual(errors.getvalue(), "")


class CombiGoldenStructureGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_digest_binds_exact_case_schemas_sent_by_runtime(self):
        dataset, captures = _combi_inputs()
        report = evaluate(dataset, _json(captures))
        self.assertTrue(report["structure_passed"])
        self.assertEqual(report["schema_valid_count"], 3)

        def digest(value):
            return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

        schema_hashes = {}
        for case_id, layout in json.loads(dataset)["cases"].items():
            sent = []

            async def invoke(_messages, schema):
                sent.append(schema)
                return captures["responses"][case_id]

            source = replace(baseline(layout["menu"], layout["rack_count"] == 2),
                             humidity_available=layout["humidity_available"])
            await generate_candidate(invoke, evidence=Evidence("COMPLETE", "PASSED", True, False),
                                     baseline=source, context={})
            self.assertEqual(len(sent), 1)
            schema_hashes[case_id] = digest(sent[0])
        self.assertEqual(len(set(schema_hashes.values())), 3)
        self.assertEqual(report["schema_sha256"], digest(schema_hashes))
        self.assertNotIn("mackerel-dry", str(report))

    def test_case_schema_checks_menu_layout_humidity_and_exact_numeric_bounds(self):
        dataset, captures = _combi_inputs()
        cases = (
            ("rice", json.dumps(proposed("MACKEREL"))),
            ("rice", captures["responses"]["rice"].replace("1.2", "1.14999999999999999")),
            ("rice", json.dumps(proposed(pan_positions=[{"rack": 2, "shelf": 1}]))),
            ("mackerel-dry", json.dumps(proposed("MACKEREL"))),
            ("mackerel-dry", json.dumps(proposed("MACKEREL", True, transition_duration_seconds=179))),
            ("mackerel-dry", json.dumps(proposed("MACKEREL", True, pan_positions=[{"rack": 1, "shelf": 1}] * 2))),
        )
        for case_id, raw in cases:
            with self.subTest(case_id=case_id, raw=raw):
                responses = captures | {"responses": captures["responses"] | {case_id: raw}}
                report = evaluate(dataset, _json(responses))
                self.assertFalse(report["structure_passed"])
                self.assertEqual((report["schema_invalid_count"], report["schema_valid_count"]), (1, 2))
        responses = captures | {"responses": captures["responses"] | {
            "rice": captures["responses"]["rice"].replace("1.2", "1.15")}}
        self.assertTrue(evaluate(dataset, _json(responses))["structure_passed"])

    def test_invalid_combi_case_manifest_fails_before_returning_a_result(self):
        dataset, captures = _combi_inputs()
        manifest = json.loads(dataset)
        for changes in ({"menu": []}, {"humidity_available": False}, {"humidity_available": 1},
                        {"rack_count": True}, {"rack_count": 3}, {"pan_count": 11}, {"pan_count": 0},
                        {"pan_count": 1.0}, {"input_sha256": "incomplete"}, {"unexpected": "field"}):
            with self.subTest(changes=changes):
                cases = manifest["cases"] | {"rice": manifest["cases"]["rice"] | changes}
                new_dataset = _json(manifest | {"cases": cases})
                with self.assertRaises(GoldenInputError):
                    evaluate(new_dataset, _json(captures | {"dataset_sha256": sha256(new_dataset).hexdigest()}))


if __name__ == "__main__":
    unittest.main()
