"""Exercise the candidate wiring and the real bounded renderer loop with a virtual clock."""
import asyncio
import os
from pathlib import Path
import runpy
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import AsyncMock, patch

P = Path(__file__).resolve().parent
mounted = os.environ.get("FOODTECH_COMBINED_TEST_ROOT")
combined = Path(mounted) if mounted else P
private = combined if mounted else combined / "private-clock"
B = runpy.run_path(str(private / "trial-browser.py"))
D = SimpleNamespace(**runpy.run_path(str(private / "cdp-reference-probe.py")))
schedule = runpy.run_path(str(combined / "phase-schedule.py"))["frozen_windows"]
RUN = "5cb0941b-8030-4ef2-9e8b-d29182e41b54"
DOC = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
phases = schedule(RUN, 100_000)["phases"]
gate = B["observe_private_phase"]


class Tests(TestCase):
    def test_three_phase_execution_with_original_probe_limit(self):
        current = phases[0]["mockStartMs"] * 1_000_000 - 6_000_000_000
        all_attempts = []
        for phase in phases:
            target = phase["lastSampleMs"] * 1_000_000
            p = D.RendererProbe(None, None, RUN.replace("-", ""), snapshot_limit=2600)
            calls = []
            events = []

            async def exchange():
                return SimpleNamespace(send=current, receive=current + 200)
            p.exchange = exchange

            async def cdp(*args):
                calls.append(current)
                row = None if current < target else {"documentEpoch": DOC,
                    "lastAbsentRendererNs": target - 4_000_000, "firstVisibleRendererNs": target}
                return {"result": {"value": {"rendererNs": current, "documentEpoch": DOC,
                                               "foreground": True, "row": row}}}

            async def sleep(delay):
                nonlocal current
                current += (20_000_000 if delay == .02 else round(delay * 1_000_000_000))

            def anchor(**_):
                return D.r.Snapshot(DOC, current, D.r.m.Interval(current, current + 1000), True)

            with (patch.dict(gate.__globals__, {"now": lambda: current // 1_000_000}),
                  patch.dict(D.RendererProbe.observe.__globals__, {"time_ns": lambda: current}),
                  patch.object(D.asyncio, "sleep", sleep),
                  patch.object(D.r, "anchor", anchor)):
                result = asyncio.run(gate(p, cdp, phase, events.append))
            self.assertEqual(events, [])
            self.assertEqual(calls[0] // 1_000_000, phase["mockStartMs"] - 1500)
            self.assertLess(len(calls), 2600)
            self.assertEqual(result["firstVisibleRendererNs"], target)
            all_attempts.append(len(calls))
        self.assertEqual(len(all_attempts), 3)

    def test_late_arming_rejected_without_probing(self):
        phase = phases[1]
        p = SimpleNamespace(observe=AsyncMock())
        output = []
        with patch.dict(gate.__globals__, {"now": lambda: phase["firstSampleMs"]}):
            with self.assertRaisesRegex(ValueError, "first sample"):
                asyncio.run(gate(p, None, phase, output.append))
        p.observe.assert_not_called()
        self.assertEqual(output, [{"kind": "BROWSER_PROBE_STOP", "phase": "sustained", "code": "PHASE_ARMING"}])

    def test_known_unknown_and_timeout_failures_emit_only_fixed_codes(self):
        phase = phases[1]
        for error, expected in [(ValueError("renderer probe budget exceeded"), "PROBE_BUDGET"),
                                (ValueError("data that must not reach logs"), "PROBE_CONTRACT"),
                                (TimeoutError("unsanitized detail"), "OBSERVATION_DEADLINE")]:
            with self.subTest(expected=expected):
                p = SimpleNamespace(observe=AsyncMock(side_effect=error))
                output = []
                with patch.dict(gate.__globals__, {"now": lambda: phase["mockStartMs"]}):
                    with self.assertRaises(type(error)):
                        asyncio.run(gate(p, None, phase, output.append))
                p.observe.assert_awaited_once_with(None, 30, deadline_ms=phase["renderObservationDeadlineMs"])
                self.assertEqual(output, [{"kind": "BROWSER_PROBE_STOP", "phase": "sustained", "code": expected}])

    def test_window_mismatch_cannot_relax_observation(self):
        phase = dict(phases[1], renderObservationDeadlineMs=phases[1]["renderObservationDeadlineMs"] + 1)
        p = SimpleNamespace(observe=AsyncMock())
        output = []
        with self.assertRaisesRegex(ValueError, "window"):
            asyncio.run(gate(p, None, phase, output.append))
        p.observe.assert_not_called()
        self.assertEqual(output[0]["code"], "PHASE_CONTRACT")


if __name__ == "__main__":
    main()
