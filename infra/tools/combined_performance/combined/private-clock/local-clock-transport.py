"""Local-only mTLS reference-clock candidate. No AWS clients or production inputs."""
import asyncio
from dataclasses import dataclass
import json
import re
import ssl
import time
from uuid import uuid4

PAT = re.compile(r"[0-9a-f]{32}")
MAX_FRAME = 256

def monotonic():
    return time.monotonic_ns()


async def frame(reader, *, timeout=.4):
    wire=await asyncio.wait_for(reader.readline(),timeout)
    if not wire.endswith(b"\n") or len(wire)>MAX_FRAME:
        raise ValueError("bad timing frame")
    def no_duplicates(pairs):
        data=dict(pairs)
        if len(data)!=len(pairs):raise ValueError("duplicate timing field")
        return data
    answer=json.loads(wire,object_pairs_hook=no_duplicates)
    if type(answer) is not dict:
        raise ValueError("bad timing object")
    return answer


def wire(obj):
    result=json.dumps(obj,separators=(",",":")).encode()+b"\n"
    if len(result)>MAX_FRAME: raise ValueError("bad timing frame")
    return result


@dataclass
class Counter:
    exchanges: int = 0
    refused: int = 0


class Anchor:
    def __init__(self, run, roles, admit=None):
        if not PAT.fullmatch(run) or not roles:
            raise ValueError("invalid synthetic scope")
        self.run=run
        self.admit=admit if admit is not None else lambda: True
        self.roles=frozenset(roles)
        self.epoch=uuid4().hex
        self.seen={r:0 for r in roles}
        self.nonces={r:set() for r in roles}
        self.counter=Counter()

    async def stream(self, reader, writer):
        try:
            cert=writer.get_extra_info("peercert")
            peer=[value for part in cert.get("subject",()) for k,value in part if k=="commonName"]
            if len(peer)!=1 or peer[0] not in self.roles:
                raise ValueError("unapproved clock client")
            role=peer[0]
            while not reader.at_eof():
                request=await frame(reader)
                observed=monotonic()
                if (not self.admit() or set(request)!={"run","nonce","seq"} or request["run"]!=self.run or
                   type(request["seq"]) is not int or not self.seen[role]<request["seq"]<=30000 or
                   not isinstance(request["nonce"],str) or not PAT.fullmatch(request["nonce"]) or
                   request["nonce"] in self.nonces[role]):
                    raise ValueError("foreign or replayed timing exchange")
                self.seen[role]=request["seq"]
                self.nonces[role].add(request["nonce"])
                reference_send=monotonic()
                writer.write(wire(dict(run=self.run,nonce=request["nonce"],seq=request["seq"],
                                       epoch=self.epoch,observed=observed,sent=reference_send)))
                await writer.drain()
                self.counter.exchanges+=1
        except (ValueError,OSError,EOFError,asyncio.TimeoutError,AttributeError):
            self.counter.refused+=1
        finally:
            writer.close()
            try:await writer.wait_closed()
            except OSError:pass


async def exchange(reader,writer,*, run,role,seq,expected_epoch,trace_type):
    nonce=uuid4().hex
    encoded=wire(dict(run=run,seq=seq,nonce=nonce))
    start=monotonic()
    writer.write(encoded)
    await writer.drain()
    body=await frame(reader)
    finish=monotonic()
    if (set(body)!={"run","nonce","seq","epoch","observed","sent"} or body["run"]!=run or
            body["seq"]!=seq or body["nonce"]!=nonce or not isinstance(body["epoch"],str) or
            not PAT.fullmatch(body["epoch"]) or expected_epoch is not None and body["epoch"]!=expected_epoch):
        raise ValueError("response not correlated to the verified session")
    return trace_type(run,role,body["epoch"],nonce,start,body["observed"],body["sent"],finish)


async def bind(anchor, context):
    if context.verify_mode!=ssl.CERT_REQUIRED:
        raise ValueError("client certificate authentication required")
    return await asyncio.start_server(anchor.stream,"127.0.0.1",0,ssl=context,limit=MAX_FRAME,
                                      ssl_handshake_timeout=2)


async def connect(port, context):
    if context.verify_mode!=ssl.CERT_REQUIRED or not context.check_hostname:
        raise ValueError("reference certificate and hostname required")
    return await asyncio.open_connection("127.0.0.1",port,ssl=context,server_hostname="clock.test",
                                         limit=MAX_FRAME,ssl_handshake_timeout=2)
