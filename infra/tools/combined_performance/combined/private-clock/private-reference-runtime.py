"""Single-run clock listener and audit channel. No AWS clients or data access."""
import asyncio
from hashlib import sha256
from ipaddress import IPv4Address
import json
from pathlib import Path
import re
import runpy
CAP=runpy.run_path(str(Path(__file__).with_name("capture-contract.py")))
import signal
import ssl
import time

P=Path(__file__).resolve().parent
WIRE=runpy.run_path(str(P/"local-clock-transport.py"))
CB=runpy.run_path(str(P/"clockbound-source.py"))
MAX_BODY=CAP["MAX_BODY"]
MAX_SAMPLE_WIDTH=10_000_000
MAX_CALL=5_000_000
MAX_BETWEEN_SAMPLES=100_000_000
ROLES=frozenset({"mock","collector","worker-normal","worker-sustained","worker-burst","core","chrome"})


class Capture:
    def __init__(self,program,epoch,source_sha256,*,program_sha256,max_samples=CAP["SAMPLES"],period_ms=CAP["PERIOD_MS"]):
        if (type(period_ms) is not int or not 10<=period_ms<=50 or not 8<=max_samples<=CAP["SAMPLES"]
                or not re.fullmatch(r"[0-9a-f]{64}",source_sha256)):
            raise ValueError("invalid clock capture bound")
        exe=Path(program)
        if (not exe.is_absolute() or exe.is_symlink() or not exe.is_file()
                or not re.fullmatch(r"[0-9a-f]{64}",program_sha256)):
            raise ValueError("capture executable is not a pinned regular file")
        self.program,self.program_sha256,self.epoch,self.digest=str(exe),program_sha256,epoch,source_sha256
        self.max_samples,self.period_ms=max_samples,period_ms
        self.rows=[]
        self.proc=self.reader=None
        self.ready=asyncio.Event()
        self.failure=None
        self.sealed=False
        self.exit=None
        self._last_after=None

    @property
    def healthy(self):
        return (self.ready.is_set() and self.failure is None and not self.sealed
                and 0<=time.monotonic_ns()-self._last_after<=MAX_BETWEEN_SAMPLES)

    async def start(self):
        with open(self.program,"rb") as inp:
            actual=sha256(inp.read()).hexdigest()
        if actual!=self.program_sha256:
            raise ValueError("capture executable digest differs")
        self.proc=await asyncio.create_subprocess_exec(self.program,self.epoch,str(self.max_samples),str(self.period_ms),
                stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE,limit=1024)
        self.reader=asyncio.create_task(self._capture())
        try:
            await asyncio.wait_for(self.ready.wait(),3)
            if not self.healthy:
                raise RuntimeError("independent UTC clock is not qualified")
        except BaseException:
            await self.close()
            raise

    def _append(self,line):
        item=json.loads(line)
        if (type(item) is not dict or set(item)!=CB["FIELDS"] or item["epoch"]!=self.epoch
                or item["sequence"]!=len(self.rows)+1 or item["status"]!="SYNCHRONIZED"
                or len(self.rows)>=self.max_samples):
            raise ValueError("clock sample does not bind to active capture")
        a,b=item["monotonicBeforeNs"],item["monotonicAfterNs"]
        lo,hi=CB["utc_ns"](item["earliest"]),CB["utc_ns"](item["latest"])
        if (type(a) is not int or type(b) is not int or not 0<b-a<=MAX_CALL
                or not 0<=hi-lo<=MAX_SAMPLE_WIDTH
                or self._last_after is not None and not 0<a-self._last_after<=MAX_BETWEEN_SAMPLES):
            raise ValueError("clock capture is too wide or lost scheduled samples")
        self.rows.append(item)
        self._last_after=b

    async def _capture(self):
        try:
            while line:=await asyncio.wait_for(self.proc.stdout.readline(),.25):
                self._append(line)
                if len(self.rows)>=8:
                    self.ready.set()
            self.exit=await self.proc.wait()
            report=json.loads(await asyncio.wait_for(self.proc.stderr.readline(),.5))
            if (set(report)!={"emitted","stopRequested"} or report["stopRequested"] is not True
                    or type(report["emitted"]) is not int or report["emitted"]!=len(self.rows) or
                    not self.sealed or self.exit!=0):
                raise ValueError("capture terminated without a complete authorized seal")
        except (ValueError,OSError,asyncio.TimeoutError) as ex:
            self.failure=type(ex).__name__
        finally:
            self.ready.set()

    async def finish(self):
        if not self.healthy:
            raise ValueError("cannot seal a stale or disrupted clock")
        # Wait for a genuine post-workload UTC sample even when the final
        # workload/clock receipt occurred immediately before the audit request.
        await asyncio.sleep(.06)
        if not self.healthy or self.proc.returncode is not None:
            raise ValueError("clock failed before the trailing sample")
        self.sealed=True
        self.proc.send_signal(signal.SIGUSR1)
        await asyncio.wait_for(self.reader,2)
        if self.failure is not None:
            raise ValueError("clock capture did not finish cleanly")
        CB["read_trace"](self.rows,epoch=self.epoch,source_sha256=self.digest,source_verified=True,
                         max_sample_width_ns=MAX_SAMPLE_WIDTH,max_call_ns=MAX_CALL,expected_samples=len(self.rows),
                         capture_exit=self.exit)
        return self.rows

    async def close(self):
        if self.proc is not None and self.proc.returncode is None:
            self.proc.kill()
            await self.proc.wait()
        if self.reader is not None:
            if not self.reader.done():
                self.reader.cancel()
            try:
                await self.reader
            except asyncio.CancelledError:
                pass


class Service:
    def __init__(self,run,roles):
        if not WIRE["PAT"].fullmatch(run) or not roles or not set(roles)<=ROLES:
            raise ValueError("invalid private trial scope")
        self.run=run
        self.state="starting"
        self.anchor=WIRE["Anchor"](run,roles,admit=lambda:self.state=="ready" and self.capture.healthy)
        self.capture=None
        self.body=None
        self.audit_nonces=set()
        self.seal_lock=asyncio.Lock()
        self.audit_reads=0

    async def start(self,capture,ip,port,context,*,test_loopback=False):
        address=IPv4Address(ip)
        private=any(address.packed[0]==x for x in (10,172,192)) and (
            address.packed[0]==10 or (address.packed[0]==172 and 16<=address.packed[1]<=31)
            or (address.packed[:2]==bytes((192,168))))
        if (not private and not (test_loopback and address.is_loopback)) or context.verify_mode!=ssl.CERT_REQUIRED:
            raise ValueError("private bind and mutual TLS required")
        if (port!=9443 and not (test_loopback and port==0)) or capture.epoch!=self.anchor.epoch:
            raise ValueError("unreviewed clock port or capture epoch")
        self.capture=capture
        try:
            await capture.start()
            self.state="ready"
            return await asyncio.start_server(self.stream,ip,port,ssl=context,limit=256,ssl_handshake_timeout=2)
        except BaseException:
            self.state="failed"
            await capture.close()
            raise

    async def stream(self,reader,writer):
        cert=writer.get_extra_info("peercert") or {}
        names=[v for part in cert.get("subject",()) for k,v in part if k=="commonName"]
        if len(names)==1 and names[0] in self.anchor.roles:
            await self.anchor.stream(reader,writer)
            return
        try:
            if names!=["audit"]:
                return
            request=await WIRE["frame"](reader)
            nonce=request.get("nonce")
            if (set(request)!={"op","run","nonce"} or request["run"]!=self.run or type(nonce) is not str
                    or not WIRE["PAT"].fullmatch(nonce) or nonce in self.audit_nonces or len(self.audit_nonces)>=32):
                return
            self.audit_nonces.add(nonce)
            op=request["op"]
            if op=="ready":
                writer.write(WIRE["wire"]({"run":self.run,"epoch":self.anchor.epoch,"nonce":nonce,
                              "ready":self.state=="ready" and self.capture.healthy}))
                await writer.drain()
                return
            async with self.seal_lock:
                if op=="seal":
                    if self.state!="ready" or not all(n>=2 for n in self.anchor.seen.values()):
                        return
                    self.state="sealing"
                    rows=await self.capture.finish()
                    result={"epoch":self.anchor.epoch,"run":self.run,"sourceSha256":self.capture.digest,
                            "expectedSamples":len(rows),"captureExit":self.capture.exit,
                            "lastSequenceByRole":self.anchor.seen,"rows":rows}
                    body=json.dumps(result,sort_keys=True,separators=(",",":")).encode()
                    if len(body)>MAX_BODY:
                        raise ValueError("maximum evidence body exceeded")
                    self.body=body
                    self.state="sealed"
                elif op!="fetch":
                    return
                if self.state!="sealed" or self.audit_reads>=2:
                    return
                self.audit_reads+=1
                writer.write(WIRE["wire"]({"run":self.run,"epoch":self.anchor.epoch,"nonce":nonce,
                                           "bytes":len(self.body),"sha256":sha256(self.body).hexdigest()}))
                writer.write(self.body)
                await asyncio.wait_for(writer.drain(),2)
        except (OSError,ValueError,asyncio.TimeoutError):
            if self.state=="sealing":
                self.state="failed"
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
