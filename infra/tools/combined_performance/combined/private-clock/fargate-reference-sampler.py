"""Bound one timing stream to a review-issued task role, endpoint and epoch."""
import asyncio
from collections import deque
from contextlib import contextmanager
from dataclasses import asdict
from ipaddress import IPv4Address,IPv4Network
from pathlib import Path
import re
import runpy
import ssl
from tempfile import TemporaryDirectory
from threading import Event,Lock,Thread
import time
from uuid import UUID

HERE=Path(__file__).resolve().parent
W=runpy.run_path(str(HERE/"local-clock-transport.py"))
E=runpy.run_path(str(HERE/"monotonic-causal-bracket.py"))
T=runpy.run_path(str(HERE/"event-tape.py"))
ROLES=frozenset({"collector","worker-normal","worker-sustained","worker-burst","core","chrome"})
DESTINATION=IPv4Network("10.42.0.32/27")
EPOCH=re.compile(r"[a-f0-9]{32}")
FIELDS={"TRIAL_CLOCK_CA_PEM":"ca","TRIAL_CLOCK_CLIENT_CERT":"leaf","TRIAL_CLOCK_CLIENT_KEY":"key"}
TICK_NS=20_000_000
LIMIT=22000


def load_parameters(env,run,expected_role):
    addr=IPv4Address(env["TRIAL_CLOCK_IPV4"])
    epoch=env["TRIAL_CLOCK_EPOCH"]
    if (str(UUID(run))!=run or UUID(run).version!=4 or expected_role not in ROLES or
        env.get("TRIAL_CLOCK_ROLE")!=expected_role or not EPOCH.fullmatch(epoch)
        or addr not in DESTINATION or not DESTINATION.network_address+3<addr<DESTINATION.broadcast_address):
        raise ValueError("wrong scoped Fargate clock parameters")

    # Remove scoped TLS material from the caller's runtime mapping. It must
    # never be forwarded to the browser process or its subprocesses.
    values={key:env.pop(name) for name,key in FIELDS.items()}
    if any(type(val) is not str or not 0<len(val)<=16384 for val in values.values()):
        raise ValueError("invalid private clock TLS bundle")
    sslctx=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    sslctx.minimum_version=ssl.TLSVersion.TLSv1_3
    sslctx.load_verify_locations(cadata=values["ca"])
    with TemporaryDirectory(prefix="ft-clock-client-",dir="/dev/shm") as tmp:
        root=Path(tmp)
        leaf,key=root/"client.crt",root/"client.key"
        leaf.touch(0o600)
        key.touch(0o600)
        leaf.write_text(values["leaf"])
        key.write_text(values["key"])
        sslctx.load_cert_chain(leaf,key)
    return str(addr),epoch,sslctx


class Sampler:
    def __init__(self,*,run,role,epoch,ip,context,port=9443,test_loopback=False):
        a=IPv4Address(ip)
        if (str(UUID(run))!=run or UUID(run).version!=4 or role not in ROLES or not EPOCH.fullmatch(epoch)
            or not (a in DESTINATION and port==9443 or test_loopback and a.is_loopback)
            or context.verify_mode!=ssl.CERT_REQUIRED or not context.check_hostname):
            raise ValueError("unsafe or unbound Fargate clock connection")
        self.run,self.role,self.epoch=run,role,epoch
        self.target,self.context=(ip,port),context
        self.stop=Event()
        self.ready=Event()
        self.mutex=Lock()
        self.samples=deque()
        self.error=None
        self._worker=Thread(target=self._thread,name="ft-trial-reference",daemon=True)
        self._loop=self._sequence_gate=self._reader=self._writer=None

    def _thread(self):
        try:
            asyncio.run(self._listen())
        except Exception as error:
            with self.mutex:
                self.error=type(error).__name__
        finally:
            self.ready.set()

    async def _listen(self):
        ip,p=self.target
        self._loop=asyncio.get_running_loop()
        self._sequence_gate=asyncio.Lock()
        self._reader,self._writer=await asyncio.wait_for(asyncio.open_connection(ip,p,ssl=self.context,
                      server_hostname="clock.test",limit=256,ssl_handshake_timeout=2),3)
        deadline=time.monotonic_ns()
        try:
            while True:
                await self._exchange()
                self.ready.set()
                if self.stop.is_set():
                    break
                now=time.monotonic_ns()
                # Absolute monotonic slots. Never send a backlog after a stall.
                steps=max(1,(now-deadline)//TICK_NS+1)
                deadline+=steps*TICK_NS
                await asyncio.sleep(max(0,deadline-time.monotonic_ns())/1_000_000_000)
        finally:
            self._writer.close()
            await self._writer.wait_closed()

    async def _exchange(self):
        async with self._sequence_gate:
            with self.mutex:
                seq=len(self.samples)+1
            if seq>LIMIT:
                raise ValueError("bounded sample quota ended")
            row=await W["exchange"](self._reader,self._writer,run=UUID(self.run).hex,role=self.role,seq=seq,
                        expected_epoch=self.epoch,trace_type=E["Exchange"])
            if not 0<row.send<row.receive or not 0<row.ref_receive<=row.ref_send:
                raise ValueError("invalid timing frame")
            with self.mutex:
                self.samples.append(row)
            return row

    def check(self):
        with self.mutex:
            if self.error or not self.samples or time.monotonic_ns()-self.samples[-1].receive>350_000_000:
                raise ValueError("Fargate clock reference lost or stale")

    async def inline_probe(self):
        # CDP lookups obtain two brackets from the existing TLS connection;
        # the background thread keeps it alive between the three browser phases.
        self.check()
        if self.stop.is_set() or not self._loop or not self._loop.is_running():
            raise ValueError("reference sampler is not live")
        execution=asyncio.run_coroutine_threadsafe(self._exchange(),self._loop)
        return await asyncio.wait_for(asyncio.wrap_future(execution),.7)

    @contextmanager
    def capture(self,emit):
        self._worker.start()
        try:
            if not self.ready.wait(4):
                raise TimeoutError("trial reference did not answer in the startup window")
            self.check()
            yield self
            self.check()
        finally:
            self.stop.set()
            self._worker.join(timeout=2)
        if self._worker.is_alive() or self.error or len(self.samples)<2:
            raise ValueError("incomplete trial clock capture")
        rows=list(self.samples)
        for index in range(0,len(rows),24):
            emit({"kind":"CAUSAL_CLOCK_BATCH","run":self.run,"clockRole":self.role,"epoch":self.epoch,
                  "sequenceStart":index+1,"exchanges":[asdict(x) for x in rows[index:index+24]]})
        emit({"kind":"CAUSAL_CLOCK_DONE","run":self.run,"clockRole":self.role,"epoch":self.epoch,"exchangeCount":len(rows)})


class ReceiptTap:
    def __init__(self,profile,sampler,emit):
        self.profile,self.sampler,self.emit=profile,sampler,emit
        self.tape=T["EventTape"]()

    def now(self):
        self.sampler.check()
        return self.tape.now()

    def frame(self,row):
        self.sampler.check()
        if row["kind"]=="CUSTOMER_API_DONE":
            original=row.get("apiObservedMonoNs")
            if type(original) is not dict or set(original)!={"ready","completed"}:
                raise ValueError("missing original ASGI boundaries")
        elif row["kind"] in T["FIELDS"]:
            row={**row,"causalMonoNs":self.tape.pin(row)}
        elif row["kind"]=="JEYUK_COLLECTOR_BODY":
            # Use the same original received timestamp as the ingested rows.
            row={**row,"causalMonoNs":{"receivedMs":self.tape.pin({"kind":"GENERIC_INGRESS","observedMs":row["receivedMs"]})["observedMs"]}}
        self.emit(row)
