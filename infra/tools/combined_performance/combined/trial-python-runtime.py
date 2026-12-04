"""Dedicated Fargate entry for a frozen synthetic run; never use in service images."""
from hashlib import sha256
import asyncio
from importlib.util import module_from_spec,spec_from_file_location
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import ssl
from threading import Lock
import time

import boto3
from botocore.config import Config
import httpx
import uvicorn
from starlette.responses import HTMLResponse

from foodtech_collection_adapter.aws_flow import DynamoOrderedIngestor
from foodtech_collection_adapter.jeyuk_aws import DynamoJeyukIngestor
from foodtech_collection_adapter.rest import RestMockClient
from foodtech_business_api.cooking_store import DynamoCookingStore
from foodtech_standardization_worker.aws_flow import DynamoStandardizationWorker

HERE=Path(__file__).resolve().parent
PRIVATE=ipaddress.ip_network("10.42.0.32/27")
REGION="ap-southeast-2"
CORE_NAME="core.sdf.foodtech.invalid"
MOCK_NAME="mock.sdf.foodtech.invalid"
OUT=Lock()


def load(name):
    s=spec_from_file_location(name,HERE/(name+".py"))
    m=module_from_spec(s);s.loader.exec_module(m)
    return m


S=load("phase-schedule")
K=load("task-clock-capture")


def now():return time.time_ns()//1_000_000


def sleep_until(ms):
    while (remain:=ms-now())>0:
        time.sleep(min(.1,remain/1000))


def exact_address(value):
    ip=ipaddress.ip_address(value)
    if ip not in PRIVATE or not 35 < int(str(ip).split(".")[-1]) < 63:
        raise ValueError("address not inside the dedicated private task subnet")
    return str(ip)


def validate(env, body, digest):
    if env.get("AWS_EXECUTION_ENV")!="AWS_ECS_FARGATE" or sha256(body).hexdigest()!=digest:
        raise ValueError("Fargate and immutable experiment manifest are required")
    account=env.get("FOODTECH_TRIAL_ACCOUNT","")
    if re.fullmatch(r"[0-9]{12}",account) is None:
        raise ValueError("reviewed runtime account required")
    plan=json.loads(body)
    run,role=env["FOODTECH_TRIAL_RUN"],env["FOODTECH_TRIAL_PROFILE"]
    if role not in ("collector","worker","core","chrome") or plan["run"]!=run:
        raise ValueError("unexpected trial role or run")
    windows=S.frozen_windows(run,int(env["TRIAL_PHASE_BASE_MS"]))
    if len(plan["generic"])!=490 or len(plan["jeyuk"])!=90 or len(plan["jobs"])!=3 or len(plan["subjects"])!=2:
        raise ValueError("unexpected frozen corpus")
    slug="sdf-"+run.replace("-","")[:16]
    if role in ("collector","worker"):
        t=env["FOODTECH_DATA_TABLE"]
        if re.fullmatch(r"FoodtechCombinedFoundation-dev-TrialTable-[A-Za-z0-9]+",t) is None:
            raise ValueError("require isolated trial table")
        expected=f"https://sqs.{REGION}.amazonaws.com/{account}/ft-{slug}-"
        if env["FOODTECH_ORDERED_QUEUE_URL"]!=expected+"ordered.fifo":
            raise ValueError("require exact run queue")
        if role=="worker" and (env["FOODTECH_STANDARDIZATION_DLQ_URL"]!=expected+"quality.fifo"
                or env.get("FOODTECH_COOKING_TABLE")!="foodtech-cooking-jobs-dev"
                or env.get("FOODTECH_AUTH_TABLE")!="foodtech-auth-sessions-dev"
                or env.get("FOODTECH_PRINCIPAL_PROVISIONING_ENABLED")!="true"):
            raise ValueError("incorrect Worker authority")
    return role,run,slug,plan,windows


def write_secret(name,value):
    if not value or len(value)>65536:
        raise ValueError("missing temporary TLS material")
    dest=Path("/trial-scratch")/name
    fd=os.open(dest,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,"w") as f:
        f.write(value)
    return dest


def client(phase, ca, host):
    dest=exact_address(host); base=f"https://{dest}:{phase['mockPort']}"
    # The fixed private IPv4 identifies the ENI while TLS verifies the scoped DNS SAN.
    def require_sni(request):
        if request.url.host!=dest or request.url.port!=phase["mockPort"]:
            raise ValueError("different Mock destination")
        request.extensions["sni_hostname"]=MOCK_NAME
    return httpx.Client(base_url=base,verify=ssl.create_default_context(cafile=str(ca)),trust_env=False,
                        timeout=httpx.Timeout(5.5,connect=2.0),event_hooks={"request":[require_sni]})


def emit_factory(run,role):
    def emit(record):
        if record.get("run",run)!=run:
            raise ValueError("foreign trial evidence")
        line=json.dumps({"role":role,"run":run,**record},allow_nan=False,separators=(",",":"))
        if len(line)>16384:
            raise ValueError("oversize trial record")
        with OUT:print(line,flush=True)
    return emit


def collector(env,session,run,plan,windows,emit):
    C,J,P=map(load,("phase-collector","jeyuk-observer","jeyuk-poll-evidence"))
    ca=write_secret("mock-ca.pem",env.pop("TRIAL_CA_PEM"))
    who,password=env.pop("TRIAL_CLIENT_ID"),env.pop("TRIAL_CLIENT_SECRET")
    target,queue=env["FOODTECH_DATA_TABLE"],env["FOODTECH_ORDERED_QUEUE_URL"]
    config=Config(connect_timeout=2,read_timeout=4,retries={"total_max_attempts":1})
    class CollectorSession:
        def resource(self,service):
            return session.resource(service,config=config)
        def client(self,service):
            return session.client(service,config=config)
    bounded=CollectorSession()
    for w in windows["phases"]:
        name=w["phase"]
        cases=[r for r in plan["generic"] if r["phase"]==name]
        job=next(x for x in plan["jobs"] if x["phase"]==name)
        js=[r for r in plan["jeyuk"] if r["fixture"]==job["fixture"]]
        obs=J.JeyukReceipts(run,js,now,lambda r:emit({"kind":"JEYUK_DDB",**r}),data_table=target)
        ing=DynamoJeyukIngestor.__new__(DynamoJeyukIngestor)
        ing.table,ing.sqs,ing.queue_url=bounded.resource("dynamodb").Table(target),bounded.client("sqs"),queue
        obs.attach_collector(ing)
        with client(w,ca,env["TRIAL_MOCK_IPV4"]) as http:
            rest=RestMockClient(str(http.base_url),who,password,str(ca),client=http,profile_id="mockprofile-110")
            poller=P.PollEvidence(run=run,fixture=job["fixture"],rest=rest,now=now,
                                  sink=lambda p:emit({"kind":"JEYUK_COLLECTOR_BODY",**p}))
            report=C.collect(run=run,phase=w,generic=cases,make_ingestor=lambda:DynamoOrderedIngestor(target,queue,session=bounded),
                             jeyuk_poller=poller,jeyuk_observer=obs,jeyuk_ingestor=ing,now=now,sleep_until=sleep_until,emit=emit)
            emit({"kind":"COLLECTOR_PHASE_DONE",**report})


def worker(env,session,run,plan,windows,emit):
    W=load("phase-worker")
    phase=env["TRIAL_PHASE"]
    w=next(x for x in windows["phases"] if x["phase"]==phase)
    if not w["mockStartMs"]-80000<now()<w["mockStartMs"]-2000:
        raise ValueError("Worker not within its readiness window")
    settings=Config(connect_timeout=2,read_timeout=4,retries={"total_max_attempts":1})
    target=env["FOODTECH_DATA_TABLE"]
    app=DynamoStandardizationWorker(target,env["FOODTECH_ORDERED_QUEUE_URL"],env["FOODTECH_STANDARDIZATION_DLQ_URL"],
                                     aws_session=session,aws_config=settings)
    prefix=f"ft-combined-{run}-{phase}"
    gate=W.PhaseWorker(worker=app,run=run,phase=phase,generic=[r for r in plan["generic"] if r["phase"]==phase],
                       jeyuk=[r for r in plan["jeyuk"] if r["fixture"]==prefix],data_table=target,now=now,emit=emit)
    sleep_until(w["mockStartMs"]-1000)
    report=gate.pass_until(w["renderObservationDeadlineMs"])
    emit({"kind":"WORKER_PHASE_DONE",**report})
    if report["status"]!="COMPLETE":
        raise ValueError("incomplete trial Worker output")


def core(env,plan,windows,emit):
    H=load("synthetic-customer-app")
    cookies={env.pop("TRIAL_OWNER_COOKIE"):(plan["subjects"][0],plan["storageIds"][0]),
             env.pop("TRIAL_OTHER_COOKIE"):(plan["subjects"][1],plan["storageIds"][1])}
    cert,key=write_secret("core-cert.pem",env.pop("TRIAL_TLS_CERT")),write_secret("core-key.pem",env.pop("TRIAL_TLS_KEY"))
    expire=windows["workloadStopMs"]/1000
    api=H.build(jobs={j["job"]:j["owner"] for j in plan["jobs"]},session_ids=cookies,
                auth_store=H.TrialDynamoAuthStore(),cooking_store=DynamoCookingStore("foodtech-cooking-jobs-dev","foodtech-auth-sessions-dev"),
                deadline=expire,emit=lambda r:emit({"kind":"CUSTOMER_API_DONE",**r}))
    async def app(scope,receive,send):
        if (scope["type"]=="http" and scope.get("scheme")=="https" and scope.get("method")=="GET"
                and scope.get("raw_path")==b"/" and not scope.get("query_string") and time.time()<expire):
            await HTMLResponse("<!doctype html><meta charset=utf-8><title>Private rehearsal</title>",
                headers={"Cache-Control":"no-store","Content-Security-Policy":"default-src 'none'; connect-src 'self'"})(scope,receive,send)
        else:
            await api(scope,receive,send)
    addrs={a for a in socket.gethostbyname_ex(socket.gethostname())[2] if ipaddress.ip_address(a) in PRIVATE}
    if len(addrs)!=1:
        raise ValueError("could not find one exact private Core interface")
    address=exact_address(addrs.pop())
    options=uvicorn.Config(app,host=address,port=8443,ssl_certfile=str(cert),ssl_keyfile=str(key),
                           log_level="warning",access_log=False,proxy_headers=False,timeout_graceful_shutdown=5)
    server=uvicorn.Server(options)
    async def finish():
        task=asyncio.create_task(server.serve())
        stop=asyncio.create_task(asyncio.sleep(max(0,expire-time.time())))
        done,_=await asyncio.wait((task,stop),return_when=asyncio.FIRST_COMPLETED)
        if stop in done:
            server.should_exit=True
        else:
            stop.cancel()
        await task
    asyncio.run(finish())


def main():
    env=dict(os.environ)
    body=(HERE/"frozen-workload.json").read_bytes()
    digest=(HERE/"frozen-workload.sha256").read_text().strip()
    role,run,slug,plan,windows=validate(env,body,digest)
    # Keep injected scoped secrets in this process, not a later child environment or stdout.
    for name in list(os.environ):
        if name.startswith("TRIAL_") and name.endswith(("_COOKIE","_CERT","_KEY","_PEM","_SECRET")):
            os.environ.pop(name,None)
    emit=emit_factory(run,role)
    with K.capture(env["ECS_CONTAINER_METADATA_URI_V4"],f"ft-{slug}-{role}",emit,account=env["FOODTECH_TRIAL_ACCOUNT"]):
        if role=="core":
            core(env,plan,windows,emit)
        elif role=="chrome":
            B=load("trial-browser")
            timeout=max(1, (windows["workloadStopMs"]-now())/1000)
            asyncio.run(asyncio.wait_for(B.run(env,plan,windows,emit,exact_address),timeout=timeout))
        else:
            session=boto3.Session(region_name=REGION)
            if role=="collector":
                collector(env,session,run,plan,windows,emit)
            else:
                worker(env,session,run,plan,windows,emit)


if __name__=="__main__":
    try:
        main()
    except Exception as exc:
        print(json.dumps({"kind":"TRIAL_STOP","reason":type(exc).__name__}),flush=True)
        raise SystemExit(2) from None
