"""Private Chrome runner without business IAM or an externally reachable debugger."""
import asyncio
from contextlib import asynccontextmanager
import itertools
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from time import time_ns

import aiohttp

ROOT=Path(__file__).resolve().parent
DOMAIN="core.sdf.foodtech.invalid"
ORIGIN="https://"+DOMAIN+":8443"


def now():return time_ns()//1_000_000

def no_checkpoint(code, phase=None):
    pass


@asynccontextmanager
async def open_browser(root,ip,ca,*,checkpoint=no_checkpoint):
    checkpoint("CHROME_CA_IMPORT")
    home=root/"home"
    nss=home/".pki"/"nssdb"
    nss.mkdir(parents=True,mode=0o700)
    for args in (["-N","--empty-password"],["-A","-n","foodtech-ephemeral-trial-ca","-t","C,,","-i",str(ca)]):
        subprocess.run(["certutil","-d",f"sql:{nss}",*args],check=True,stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL,timeout=5)
    env={"PATH":os.environ["PATH"],"HOME":str(home),"TMPDIR":str(root),"XDG_CONFIG_HOME":str(home/".config"),
         "XDG_CACHE_HOME":str(home/".cache"),"LANG":"C.UTF-8"}
    data=home/"chrome"
    checkpoint("CHROME_PROCESS")
    proc=subprocess.Popen(["chromium","--headless=new","--no-sandbox","--disable-dev-shm-usage","--disable-gpu",
        "--no-first-run","--disable-background-networking","--disable-component-update","--no-proxy-server",
        "--disable-sync","--disable-extensions","--remote-debugging-address=127.0.0.1","--remote-debugging-port=0",
        f"--host-resolver-rules=MAP {DOMAIN} {ip}, MAP * ~NOTFOUND",f"--user-data-dir={data}","about:blank"],
        env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    try:
        port_file=data/"DevToolsActivePort"
        for _ in range(100):
            if port_file.exists():break
            if proc.poll() is not None: raise RuntimeError("Chrome exited before local attachment")
            await asyncio.sleep(.05)
        port=port_file.read_text().splitlines()[0]
        checkpoint("CHROME_CDP")
        async with aiohttp.ClientSession(trust_env=False,timeout=aiohttp.ClientTimeout(total=8)) as h:
            async with h.get(f"http://127.0.0.1:{int(port)}/json/list") as r: pages=await r.json()
            url=next(x["webSocketDebuggerUrl"] for x in pages if x["type"]=="page" and x["url"]=="about:blank")
            if not url.startswith(f"ws://127.0.0.1:{int(port)}/devtools/page/"):
                raise ValueError("CDP not on exact loopback socket")
            async with h.ws_connect(url,max_msg_size=4_000_000) as ws:
                counter=itertools.count(1)
                async def cdp(name,data):
                    i=next(counter);await ws.send_json({"id":i,"method":name,"params":data})
                    while True:
                        r=await ws.receive_json(timeout=5)
                        if r.get("id")==i:
                            if "error" in r or "exceptionDetails" in r.get("result",{}):
                                raise RuntimeError("browser command failed")
                            return r["result"]
                yield cdp
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:await asyncio.to_thread(proc.wait,5)
            except subprocess.TimeoutExpired:
                proc.kill();await asyncio.to_thread(proc.wait,5)
        if data.exists():
            for _ in range(20):
                try:shutil.rmtree(data);break
                except FileNotFoundError:break
                except OSError:await asyncio.sleep(.1)
        if data.exists():raise RuntimeError("could not remove disposable browser profile")


PROBE_LEAD_MS = 1500
PHASE_NAMES = frozenset({"normal", "sustained", "burst"})
PROBE_ERRORS = {
    "renderer probe budget exceeded": "PROBE_BUDGET",
    "renderer observer document missing": "RENDERER_DOCUMENT",
    "navigation or visibility changed the renderer clock": "RENDERER_VISIBILITY",
    "stale marker from another document": "RENDERER_STALE_MARKER",
    "invalid original browser response boundary": "RESPONSE_BOUNDARY",
    "browser response observation interval too wide": "RESPONSE_INTERVAL",
}


async def observe_private_phase(renderer_probe, cdp, phase, emit):
    # Prepare navigation and authentication as before. Do not spend the
    # renderer sample budget waiting for an unrelated earlier phase.
    name = phase.get("phase")
    if not isinstance(name, str) or name not in PHASE_NAMES:
        raise ValueError("invalid private browser phase")
    start, first, deadline, target = (phase.get(key) for key in (
        "mockStartMs", "firstSampleMs", "renderObservationDeadlineMs", "designatedSecond"))
    if (any(type(v) is not int for v in (start, first, deadline, target)) or start <= 0
            or first != start + 1000 or deadline != start + 45000 or target != 30):
        emit({"kind": "BROWSER_PROBE_STOP", "phase": name, "code": "PHASE_CONTRACT"})
        raise ValueError("invalid private browser observation window")
    open_at = start - PROBE_LEAD_MS
    remaining = open_at - now()
    if remaining > 180000:
        emit({"kind": "BROWSER_PROBE_STOP", "phase": name, "code": "PHASE_CLOCK"})
        raise ValueError("private browser phase lies beyond reviewed wait")
    if remaining > 0:
        await asyncio.sleep(remaining / 1000)
    actual = now()
    if actual < open_at or actual >= first:
        emit({"kind": "BROWSER_PROBE_STOP", "phase": name, "code": "PHASE_ARMING"})
        raise ValueError("private renderer did not arm before the first sample")
    try:
        return await renderer_probe.observe(cdp, target, deadline_ms=deadline)
    except (ValueError, TimeoutError) as exc:
        code = ("OBSERVATION_DEADLINE" if isinstance(exc, TimeoutError)
                else PROBE_ERRORS.get(str(exc), "PROBE_CONTRACT"))
        emit({"kind": "BROWSER_PROBE_STOP", "phase": name, "code": code})
        raise


async def measure(cdp, *, origin, windows, jobs, owner, other, observer, bundle, emit, renderer_probe=None,
                  checkpoint=no_checkpoint):
    if not all(re.fullmatch(r"[A-Za-z0-9_-]{43}",x) for x in (owner,other)) or owner==other:
        raise ValueError("require two distinct synthetic cookies")
    async def js(expression):
        r=await cdp("Runtime.evaluate",{"expression":expression,"returnByValue":True,"awaitPromise":True})
        return r["result"].get("value")
    async def wait(expression,deadline):
        while now()<deadline:
            try:
                v=await js(expression)
                if v:return v
            except RuntimeError:
                pass
            await asyncio.sleep(.075)
        raise TimeoutError("expected private browser observation was missing")
    async def cookie(value):
        got=await cdp("Network.setCookie",{"url":origin+"/api/","path":"/api","name":"ft_session","value":value,
                                          "secure":True,"httpOnly":True,"sameSite":"Strict"})
        if not got.get("success"):raise RuntimeError("synthetic cookie rejected")
    for phase in windows:
        label=phase["phase"]
        checkpoint("CHROME_NAVIGATION",label)
        job=next(j for j in jobs if j["phase"]==label)
        path="/api/customer/cooking-jobs/"+job["job"]
        await cdp("Page.navigate",{"url":origin+"/"})
        await cdp("Page.bringToFront",{})
        await wait(f"isSecureContext && location.origin === {json.dumps(origin)} && document.title === 'Private rehearsal'",
                   phase["browserReadyDeadlineMs"])
        get_status=f"fetch({json.dumps(path)}, {{cache:'no-store'}}).then(r=>r.status)"
        checkpoint("CHROME_ANONYMOUS",label)
        await cdp("Network.deleteCookies",{"name":"ft_session","url":origin+"/api/","path":"/api"})
        if await js(get_status)!=401:raise ValueError("anonymous boundary differs")
        checkpoint("CHROME_OTHER_OWNER",label)
        await cookie(other)
        if await js(get_status)!=404:raise ValueError("other synthetic owner boundary differs")
        checkpoint("CHROME_OWNER",label)
        await cookie(owner)
        if await js(get_status)!=200:raise ValueError("owner boundary differs")
        checkpoint("CHROME_RENDERER_SETUP",label)
        await js(f'document.body.innerHTML="<div id=root></div>";window.fixtureJob={json.dumps(job["job"])};'
                 f'window.fixtureSample={phase["designatedSecond"]};')
        await js(observer);await js(bundle)
        target=phase["designatedSecond"]
        deadline=phase["renderObservationDeadlineMs"]
        checkpoint("CHROME_OBSERVATION",label)
        if renderer_probe is None:
            row=await wait(f"window.observeFixture?.observations[{target}]",deadline)
        else:
            row=await observe_private_phase(renderer_probe,cdp,phase,emit)
        checkpoint("CHROME_DISPLAY_CHECK",label)
        absent,paint=row["lastAbsentMs"],row["firstPaintMs"]
        if (row["foreground"] is not True or row["job"]!=job["job"] or row["sampleSecond"]!=target
                or not re.fullmatch(r"[a-f0-9-]{36}",row["requestId"] or "") or type(absent) is not int
                or type(paint) is not int or not absent<paint or paint-absent>2000
                or not 0<=row["receivedMs"]-absent<=2000):
            raise ValueError("unqualified target marker or absence boundary")
        timing=await js("({observed: window.observeFixture.ms(), wall: Date.now()})")
        if abs(timing["wall"]-timing["observed"])>25:
            raise ValueError("browser and host wall times diverged")
        emit({"kind":"BROWSER_DISPLAYED","phase":phase["phase"],**row})


async def run(env,plan,windows,emit,exact_address,*,checkpoint=no_checkpoint):
    checkpoint("CHROME_INPUT")
    address=exact_address(env["TRIAL_CORE_IPV4"])
    owner,other=env.pop("TRIAL_OWNER_COOKIE"),env.pop("TRIAL_OTHER_COOKIE")
    ca_text=env.pop("TRIAL_CA_PEM")
    if not ca_text.startswith("-----BEGIN CERTIFICATE-----") or len(ca_text)>65536:
        raise ValueError("unreviewed Chrome CA")
    with TemporaryDirectory(dir="/trial-scratch",prefix="chrome-") as value:
        root=Path(value)
        ca=root/"root.pem";ca.write_text(ca_text);ca.chmod(0o600)
        async with open_browser(root,address,ca,checkpoint=checkpoint) as cdp:
            await measure(cdp,origin=ORIGIN,windows=windows["phases"],jobs=plan["jobs"],owner=owner,other=other,
                          observer=(ROOT/"jeyuk-browser-observer.js").read_text(),
                          bundle=(ROOT/"customer-trial.js").read_text(),emit=emit,checkpoint=checkpoint)
            checkpoint("CHROME_PROFILE_CLEANUP")
