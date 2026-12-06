"""Reference-clock overlay for the frozen trial entry. Not a service entrypoint."""
from contextlib import contextmanager
from importlib.util import module_from_spec,spec_from_file_location
import json
import os
import re
from pathlib import Path
import runpy
import sys
from uuid import UUID

HERE=Path(__file__).resolve().parent
S=runpy.run_path(str(HERE/"fargate-reference-sampler.py"))
C=runpy.run_path(str(HERE/"cdp-reference-probe.py"))

BASE={"collector","worker","core","chrome"}
_CHROME_STAGES = frozenset({
    "FARGATE_ENTRY", "REFERENCE_CAPTURE_START", "REFERENCE_CAPTURE_READY", "REFERENCE_CAPTURE_FINISH",
    "CHROME_INPUT", "CHROME_CA_IMPORT", "CHROME_PROCESS", "CHROME_CDP",
    "CHROME_NAVIGATION", "CHROME_ANONYMOUS", "CHROME_OTHER_OWNER", "CHROME_OWNER",
    "CHROME_RENDERER_SETUP", "CHROME_OBSERVATION", "CHROME_DISPLAY_CHECK", "CHROME_PROFILE_CLEANUP",
})
_CHROME_PHASES = frozenset({"normal", "sustained", "burst"})


class ChromeStartupStage:
    def __init__(self):
        self.code, self.phase = "FARGATE_ENTRY", None

    def __call__(self, code, phase=None):
        if code not in _CHROME_STAGES or (phase is not None and phase not in _CHROME_PHASES):
            raise ValueError("unreviewed Chrome diagnostic stage")
        self.code, self.phase = code, phase

    def report(self, emit):
        emit({"kind": "BROWSER_STARTUP_STOP", "code": self.code, "phase": self.phase})


def load(path):
    spec=spec_from_file_location("published_trial_runtime",path)
    obj=module_from_spec(spec)
    spec.loader.exec_module(obj)
    return obj


def scoped_role(env):
    role=env["FOODTECH_TRIAL_PROFILE"]
    if role not in BASE or env.get("AWS_EXECUTION_ENV")!="AWS_ECS_FARGATE":
        raise ValueError("reference entry is for reviewed trial tasks only")
    if role=="worker":
        phase=env.get("TRIAL_PHASE")
        if phase not in ("normal","sustained","burst"):
            raise ValueError("missing exact worker phase")
        return role+"-"+phase
    return role


class BrowserReference(C["RendererProbe"]):
    def __init__(self,sampler):
        super().__init__(None,None,UUID(sampler.run).hex,snapshot_limit=2600)
        self.sampler=sampler
        self.reference_epoch=sampler.epoch

    async def exchange(self):
        return await self.sampler.inline_probe()


def attach(runtime,sampler,profile,emit,*,startup=None):
    tap=S["ReceiptTap"](profile,sampler,emit)
    runtime.now=tap.now
    runtime.emit_factory=lambda run,role:tap.frame
    original_load=runtime.load

    @contextmanager
    def bound_capture(uri,family,write,*,account):
        # Keep the original link-local endpoint and exact task family and
        # identity check. Do not interpret CLOCK_DRIFT metadata as time proof.
        if not re.fullmatch(r"[0-9]{12}",account):
            raise ValueError("invalid reviewed account")
        info=runtime.K.read(uri,account=account)
        arn=info["taskMetadata"]["TaskARN"]
        scoped_family=family if profile!="worker" else family+"-"+sampler.role.removeprefix("worker-")
        if info["family"]!=scoped_family:
            raise ValueError("task is not the frozen Fargate family")
        emit({"kind":"CAUSAL_CLOCK_SCOPE","run":sampler.run,"clockRole":sampler.role,
              "epoch":sampler.epoch,"taskArn":arn})
        if startup is not None:
            startup("REFERENCE_CAPTURE_START")
        with sampler.capture(emit):
            if startup is not None:
                startup("REFERENCE_CAPTURE_READY")
            yield arn
            if startup is not None:
                startup("REFERENCE_CAPTURE_FINISH")

    def resolve(name):
        obj=original_load(name)
        if name=="trial-browser":
            actual=obj.measure
            async def measure(*a,**kw):
                if kw.get("renderer_probe") is not None:
                    raise ValueError("unexpected browser clock probe")
                kw["renderer_probe"]=BrowserReference(sampler)
                return await actual(*a,**kw)
            obj.measure=measure
            if startup is not None:
                original_run=obj.run
                async def run(*a,**kw):
                    return await original_run(*a,checkpoint=startup,**kw)
                obj.run=run
        return obj

    runtime.K.capture=bound_capture
    runtime.load=resolve


def main():
    env=dict(os.environ)
    profile=env["FOODTECH_TRIAL_PROFILE"]
    role=scoped_role(env)
    run=env["FOODTECH_TRIAL_RUN"]
    addr,epoch,context=S["load_parameters"](env,run,role)
    for name in S["FIELDS"]:
        os.environ.pop(name,None)
    runtime=load(HERE/"trial-python-runtime.py")
    emit=runtime.emit_factory(run,profile)
    sampler=S["Sampler"](run=run,role=role,epoch=epoch,ip=addr,context=context)
    startup=ChromeStartupStage() if profile=="chrome" else None
    attach(runtime,sampler,profile,emit,startup=startup)
    try:
        runtime.main()
    except Exception:
        if startup is not None:
            # This writer has the frozen run and role but no sampler health dependency.
            # An unavailable clock must not suppress the diagnostic or reveal raw errors.
            startup.report(emit)
        raise


if __name__=="__main__":
    try:
        main()
    except Exception as exc:
        print(json.dumps({"kind":"TRIAL_STOP","reason":type(exc).__name__}),flush=True)
        raise SystemExit(2) from None
