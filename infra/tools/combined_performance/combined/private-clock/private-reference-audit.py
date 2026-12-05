"""Narrow mTLS client for readiness, one seal and one optional re-read."""
import asyncio
from hashlib import sha256
from ipaddress import IPv4Address,IPv4Network
import json
from pathlib import Path
import re
import runpy
import ssl
from uuid import uuid4

P=Path(__file__).resolve().parent
R=runpy.run_path(str(P/"private-reference-runtime.py"))
W=R["WIRE"]
networks=tuple(IPv4Network(x) for x in ("10.0.0.0/8","172.16.0.0/12","192.168.0.0/16"))


async def request(*,ip,port=9443,context,run,op,expected_epoch=None,expected_source=None,expected_roles=R["ROLES"],
                  test_loopback=False):
    a=IPv4Address(ip)
    if not any(a in x for x in networks) and not (test_loopback and a.is_loopback):
        raise ValueError("audit address is outside the reviewed private network")
    if (context.verify_mode!=ssl.CERT_REQUIRED or not context.check_hostname
            or (not test_loopback and port!=9443) or not re.fullmatch(r"[0-9a-f]{32}",run)
            or op not in ("ready","seal","fetch") or
            op!="ready" and (not re.fullmatch(r"[0-9a-f]{32}",expected_epoch or "")
                             or not re.fullmatch(r"[0-9a-f]{64}",expected_source or ""))):
        raise ValueError("bounded TLS, run and readback scope required")
    r,w=await asyncio.wait_for(asyncio.open_connection(ip,port,ssl=context,server_hostname="clock.test",
                                                                   limit=256,ssl_handshake_timeout=2),3)
    try:
        nonce=uuid4().hex
        w.write(W["wire"]({"run":run,"op":op,"nonce":nonce}))
        await w.drain()
        h=await W["frame"](r,timeout=3)
        if h.get("run")!=run or h.get("nonce")!=nonce or not re.fullmatch(r"[0-9a-f]{32}",h.get("epoch","")):
            raise ValueError("foreign reference header")
        epoch=h["epoch"]
        if expected_epoch is not None and epoch!=expected_epoch:
            raise ValueError("reference restarted or changed")
        if op=="ready":
            if set(h)!={"run","nonce","epoch","ready"} or h["ready"] is not True:
                raise ValueError("time source is not ready")
            return {"run":run,"epoch":epoch,"verifiedReady":True}
        if (set(h)!={"run","epoch","nonce","sha256","bytes"} or type(h["bytes"]) is not int
                or not 1<=h["bytes"]<=R["MAX_BODY"] or not re.fullmatch(r"[0-9a-f]{64}",h["sha256"])):
            raise ValueError("invalid reference evidence envelope")
        raw=await asyncio.wait_for(r.readexactly(h["bytes"]),3)
        if sha256(raw).hexdigest()!=h["sha256"]:
            raise ValueError("reference evidence digest differs")
        evidence=json.loads(raw)
        if (set(evidence)!={"epoch","run","sourceSha256","expectedSamples","captureExit","lastSequenceByRole","rows"}
                or (evidence["epoch"],evidence["run"],evidence["sourceSha256"])!=(epoch,run,expected_source)
                or set(evidence["lastSequenceByRole"])!=set(expected_roles)
                or any(type(x) is not int or not 2<=x<=30000 for x in evidence["lastSequenceByRole"].values())):
            raise ValueError("foreign or incomplete reference evidence")
        R["CB"]["read_trace"](evidence["rows"],epoch=epoch,source_sha256=expected_source,source_verified=True,
             max_sample_width_ns=R["MAX_SAMPLE_WIDTH"],max_call_ns=R["MAX_CALL"],
             expected_samples=evidence["expectedSamples"],capture_exit=evidence["captureExit"])
        return {"sha256":h["sha256"],"evidence":evidence}
    finally:
        w.close()
        await w.wait_closed()
