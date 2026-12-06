"""Private short-lived Fargate audit task, with only its own TLS material."""
import asyncio
from hashlib import sha256
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import re
import runpy
CAP=runpy.run_path(str(Path(__file__).with_name("capture-contract.py")))
import ssl
from tempfile import TemporaryDirectory
from uuid import UUID

P=Path(__file__).resolve().parent
A=runpy.run_path(str(P/"private-reference-audit.py"))
S=runpy.run_path(str(P/"fargate-reference-sampler.py"))


def scope(env,body,digest):
    if (env.get("AWS_EXECUTION_ENV")!="AWS_ECS_FARGATE" or env.get("FOODTECH_TRIAL_PROFILE")!="clock-audit"
        or env.get("TRIAL_CLOCK_ROLE")!="audit" or sha256(body).hexdigest()!=digest):
        raise ValueError("invalid frozen clock audit context")
    run=env["FOODTECH_TRIAL_RUN"]
    ip=IPv4Address(env["TRIAL_CLOCK_IPV4"])
    action=env["TRIAL_CLOCK_AUDIT_ACTION"]
    if (str(UUID(run))!=run or UUID(run).version!=4 or json.loads(body)["run"]!=run
        or ip not in S["DESTINATION"] or not S["DESTINATION"].network_address+3<ip<S["DESTINATION"].broadcast_address
        or action not in ("ready","seal","fetch")):
        raise ValueError("invalid run, action or private destination")
    epoch=env.get("TRIAL_CLOCK_EPOCH")
    source=env.get("TRIAL_CLOCK_SOURCE_SHA256")
    if action!="ready" and (not re.fullmatch("[a-f0-9]{32}",epoch or "") or not re.fullmatch("[a-f0-9]{64}",source or "")):
        raise ValueError("missing expected reference identity")
    return dict(ip=str(ip),run=UUID(run).hex,op=action,expected_epoch=epoch,expected_source=source)


def client_context(env):
    vals={key:env.pop(name) for name,key in S["FIELDS"].items()}
    if any(type(x) is not str or not 0<len(x)<=16384 for x in vals.values()):
        raise ValueError("invalid audit cert bundle")
    ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version=ssl.TLSVersion.TLSv1_3
    ctx.load_verify_locations(cadata=vals["ca"])
    with TemporaryDirectory(prefix="ft-clock-audit-",dir="/dev/shm") as d:
        path=Path(d)
        cert,key=path/"audit.crt",path/"audit.key"
        cert.touch(0o600)
        key.touch(0o600)
        cert.write_text(vals["leaf"])
        key.write_text(vals["key"])
        ctx.load_cert_chain(cert,key)
    return ctx


def publish(result,action,emit):
    if action=="ready":
        emit({"kind":"CLOCK_AUDIT_READY",**result})
        return
    doc=result["evidence"]
    rows=doc["rows"]
    if len(rows)!=doc["expectedSamples"] or not 8<=len(rows)<=CAP["SAMPLES"]:
        raise ValueError("incomplete UTC witness batch")
    for i in range(0,len(rows),CAP["ROWS_PER_FRAME"]):
        emit({"kind":"CLOCK_AUDIT_ROWS","run":doc["run"],"epoch":doc["epoch"],"sequenceStart":i+1,
              "rows":rows[i:i+CAP["ROWS_PER_FRAME"]]})
    emit({"kind":"CLOCK_AUDIT_DONE","sha256":result["sha256"],**{k:v for k,v in doc.items() if k!="rows"}})


def main():
    env=dict(os.environ)
    args=scope(env,(P/"frozen-workload.json").read_bytes(),(P/"frozen-workload.sha256").read_text().strip())
    for name in S["FIELDS"]:
        os.environ.pop(name,None)
    ctx=client_context(env)
    result=asyncio.run(A["request"](context=ctx,**args))
    publish(result,args["op"],lambda obj:print(json.dumps(obj,separators=(",",":"),allow_nan=False),flush=True))


if __name__=="__main__":
    try:
        main()
    except Exception as exc:
        print(json.dumps({"kind":"CLOCK_AUDIT_STOP","reason":type(exc).__name__}),flush=True)
        raise SystemExit(2) from None
