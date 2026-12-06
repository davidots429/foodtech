"""Exercise the candidate wiring and the real bounded renderer loop with a virtual clock."""
import asyncio
import os
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import AsyncMock, Mock, patch

P = Path(__file__).resolve().parent
mounted = os.environ.get("FOODTECH_COMBINED_TEST_ROOT")
combined = Path(mounted) if mounted else P
private = combined if mounted else combined / "private-clock"
B = runpy.run_path(str(private / "trial-browser.py"))
D = SimpleNamespace(**runpy.run_path(str(private / "cdp-reference-probe.py")))
Entry=runpy.run_path(str(private / "fargate-clock-entry.py"))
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


class StartupDiagnosticTests(TestCase):
    def test_synthetic_boundaries_are_distinct_and_fail_closed(self):
        for responses, expected in [([403], "CHROME_ANONYMOUS"),
                                    ([401, 403], "CHROME_OTHER_OWNER"),
                                    ([401, 404, 403], "CHROME_OWNER")]:
            with self.subTest(expected=expected):
                stage = Entry["ChromeStartupStage"]()
                pending = iter(responses)

                async def cdp(action, data):
                    if action == "Network.setCookie":
                        return {"success": True}
                    if action != "Runtime.evaluate":
                        return {}
                    if data["expression"].startswith("fetch("):
                        return {"result": {"value": next(pending)}}
                    return {"result": {"value": True}}

                with patch.dict(B["measure"].__globals__, {"now": lambda: 1}):
                    with self.assertRaises(ValueError):
                        asyncio.run(B["measure"](cdp, origin=B["ORIGIN"], windows=[phases[0]],
                            jobs=[{"phase": "normal", "job": "synthetic-only"}], owner="a"*43,
                            other="b"*43, observer="", bundle="", emit=Mock(), checkpoint=stage))
                self.assertEqual((stage.code, stage.phase), (expected, "normal"))

    def test_chrome_process_and_devtools_are_not_reported_as_auth_failures(self):
        with TemporaryDirectory() as directory:
            stage = Entry["ChromeStartupStage"]()
            root = Path(directory)
            runner = B["open_browser"].__wrapped__
            g = runner.__globals__

            async def exercise():
                async with B["open_browser"](root, "192.0.2.1", root/"fixture.crt", checkpoint=stage):
                    self.fail("failed startup cannot yield a connection")

            def launch(*a, **kw):
                data = root/"home"/"chrome"
                data.mkdir()
                (data/"DevToolsActivePort").write_text("12345\n")
                return Mock(poll=Mock(return_value=0))

            fake_process = SimpleNamespace(run=Mock(), Popen=launch, DEVNULL=-1)
            bad_cdp = SimpleNamespace(ClientSession=Mock(side_effect=ValueError("transport detail")),
                                      ClientTimeout=Mock())
            with patch.dict(g, {"subprocess":fake_process,"aiohttp":bad_cdp}):
                with self.assertRaises(ValueError):
                    asyncio.run(exercise())
            self.assertEqual(stage.code, "CHROME_CDP")
            self.assertFalse((root/"home"/"chrome").exists())

        with TemporaryDirectory() as directory:
            root = Path(directory)
            fake_process.run.side_effect = ValueError("CA fixture error")
            with patch.dict(g, {"subprocess":fake_process}):
                with self.assertRaises(ValueError):
                    asyncio.run(exercise())
            self.assertEqual(stage.code, "CHROME_CA_IMPORT")

    def test_failed_reference_capture_reports_without_sampler_dependent_emitter(self):
        from contextlib import contextmanager
        g = Entry["main"].__globals__
        evidence = []

        @contextmanager
        def failed_capture(emit):
            raise ValueError("untrusted failure detail")
            yield  # pragma: no cover

        sampler = SimpleNamespace(run=RUN, role="chrome", epoch="a"*32, capture=failed_capture,
                                  check=Mock(side_effect=ValueError("private clock failure")))
        k = SimpleNamespace(read=lambda *a, **kw: {
            "taskMetadata": {"TaskARN": "test-only"}, "family": "trial-chrome"})
        runtime = SimpleNamespace(load=Mock(), K=k, emit_factory=lambda *_: evidence.append)

        def run():
            with runtime.K.capture("stub", "trial-chrome", Mock(), account="123456789012"):
                self.fail("failed capture cannot enter Chrome launch")
        runtime.main = run
        fake = g["S"].copy()
        fake.update(load_parameters=lambda *args: ("test-only", "a"*32, None), Sampler=lambda **_:sampler)
        env = {"FOODTECH_TRIAL_PROFILE":"chrome","AWS_EXECUTION_ENV":"AWS_ECS_FARGATE","FOODTECH_TRIAL_RUN":RUN}
        with patch.dict(os.environ, env, clear=True), patch.dict(g, {"S":fake,"load":lambda _:runtime}):
            with self.assertRaises(ValueError):
                Entry["main"]()
        self.assertEqual(evidence[-1], {"kind":"BROWSER_STARTUP_STOP","code":"REFERENCE_CAPTURE_START","phase":None})
        self.assertNotIn("untrusted failure detail", str(evidence))
        self.assertNotIn("private clock failure", str(evidence))

    def test_raw_or_foreign_diagnostic_stage_rejected(self):
        stage = Entry["ChromeStartupStage"]()
        for code, phase in (("arbitrary detail","normal"), ("CHROME_OWNER","arbitrary detail")):
            with self.assertRaises(ValueError):
                stage(code,phase)
        self.assertEqual((stage.code,stage.phase),("FARGATE_ENTRY",None))


if __name__ == "__main__":
    main()
