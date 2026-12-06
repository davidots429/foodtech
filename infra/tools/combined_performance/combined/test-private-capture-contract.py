"""Check the image-side evidence budget without touching the network or AWS."""
from pathlib import Path
import runpy
import unittest
from uuid import UUID

P = Path(__file__).resolve().parent / "private-clock"
A = runpy.run_path(str(P / "clock-audit-task-entry.py"))
F = runpy.run_path(str(P / "fargate-reference-sampler.py"))
R = runpy.run_path(str(P / "private-reference-runtime.py"))
C = runpy.run_path(str(P / "capture-contract.py"))


class PrivateCaptureContract(unittest.TestCase):
    def test_publisher_uses_the_same_bounded_capacity_as_runtime(self):
        self.assertEqual(A["CAP"]["SAMPLES"], R["CAP"]["SAMPLES"])
        self.assertEqual(A["CAP"]["PERIOD_MS"], R["CAP"]["PERIOD_MS"])
        self.assertEqual(F["TICK_NS"], C["PERIOD_MS"] * 1_000_000)
        self.assertEqual((C["SAMPLES"] - 1) * C["PERIOD_MS"], 479_980)
        self.assertEqual(C["MAX_FRAMES"], 1_001)

    def test_full_seal_preserves_every_frame_and_the_terminal(self):
        rows = [{"sequence": i + 1} for i in range(C["SAMPLES"])]
        evidence = {"rows": rows, "expectedSamples": len(rows),
                    "run": UUID(int=1).hex, "epoch": "a" * 32}
        output = []
        A["publish"]({"evidence": evidence, "sha256": "b" * 64}, "seal", output.append)
        self.assertEqual(len(output), C["MAX_FRAMES"])
        self.assertEqual(output[-1]["kind"], "CLOCK_AUDIT_DONE")
        self.assertEqual([x for frame in output[:-1] for x in frame["rows"]], rows)
        self.assertEqual([f["sequenceStart"] for f in output[:-1]],
                         list(range(1,len(rows)+1,C["ROWS_PER_FRAME"])))

    def test_overflow_or_incomplete_evidence_is_refused(self):
        for n, expected in ((C["SAMPLES"] + 1,C["SAMPLES"] + 1),(C["SAMPLES"] - 1,C["SAMPLES"])):
            output = []
            with self.assertRaisesRegex(ValueError,"incomplete UTC witness"):
                A["publish"]({"evidence":{"rows":[{}]*n,"expectedSamples":expected}},"seal",output.append)
            self.assertEqual(output,[])


if __name__ == "__main__":
    unittest.main()
