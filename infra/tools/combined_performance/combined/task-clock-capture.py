"""Bounded clock evidence from the link-local Fargate task endpoint, not credentials."""
from contextlib import contextmanager
from http.client import HTTPConnection
import json
import re
from threading import Event, Thread
from time import monotonic_ns,time_ns
from urllib.parse import urlsplit

def valid_arn(task,account):
    return re.fullmatch(r"[0-9]{12}",account) is not None and re.fullmatch(
        rf"arn:aws:ecs:ap-southeast-2:{account}:task/[^/]+/[a-f0-9]{{32}}",task) is not None


def route(uri):
    p=urlsplit(uri)
    if (p.scheme!="http" or p.netloc!="169.254.170.2" or p.query or p.fragment
            or not re.fullmatch(r"/v4/[a-zA-Z0-9_-]{4,180}",p.path)):
        raise ValueError("unexpected task metadata URI")
    return p.path+"/task"


def read(uri, *, account, connection=HTTPConnection, wall=time_ns, mono=monotonic_ns):
    path=route(uri)
    client=connection("169.254.170.2",80,timeout=.25)
    try:
        start_wall,start_mono=wall()//1_000_000,mono()//1_000_000
        client.request("GET",path,headers={"Accept":"application/json"})
        response=client.getresponse()
        if response.status!=200:
            raise ValueError("task clock endpoint did not provide metadata")
        payload=response.read(65537)
        end_wall,end_mono=wall()//1_000_000,mono()//1_000_000
    finally:
        client.close()
    if len(payload)>65536:
        raise ValueError("too much clock metadata")
    obj=json.loads(payload)
    task,family=obj.get("TaskARN",""),obj.get("Family","")
    status,drift=obj.get("LaunchType"),obj.get("ClockDrift") or {}
    fields=("ReferenceTime","ClockErrorBound","ClockSynchronizationStatus")
    reference=drift.get("ReferenceTime")
    alternate=drift.get("ReferenceTimestamp")
    if reference is not None and alternate is not None and reference!=alternate:
        raise ValueError("conflicting task clock reference fields")
    drift={**drift,"ReferenceTime":reference if reference is not None else alternate}
    if status!="FARGATE" or not valid_arn(task,account) or not re.fullmatch(r"ft-sdf-[a-f0-9]{16}-[a-z]+",family):
        raise ValueError("not a reviewed Sydney Fargate task")
    return {"wallBeforeMs":start_wall,"monotonicBeforeMs":start_mono,"wallAfterMs":end_wall,
            "monotonicAfterMs":end_mono,"family":family,
            "taskMetadata":{"TaskARN":task,"ClockDrift":{k:drift.get(k) for k in fields}}}


@contextmanager
def capture(uri, family, emit, *, account, reader=read):
    def read_sample(uri): return reader(uri,account=account)
    first=read_sample(uri)
    arn=first["taskMetadata"]["TaskARN"]
    if first["family"]!=family:
        raise ValueError("different Fargate task family")
    emit({"kind":"CLOCK",**first})
    stop=Event()

    def run():
        for _ in range(1200):
            if stop.wait(.5):
                break
            try:
                sample=read_sample(uri)
                if sample["family"]!=family or sample["taskMetadata"]["TaskARN"]!=arn:
                    raise ValueError("trial clock identity changed")
                emit({"kind":"CLOCK",**sample})
            except (OSError,ValueError):
                emit({"kind":"CLOCK_GAP","taskArn":arn})
    thread=Thread(target=run,daemon=True)
    thread.start()
    try:
        yield arn
    finally:
        stop.set()
        thread.join(timeout=1)
        if not thread.is_alive():
            try:
                last=read_sample(uri)
                if last["family"]==family and last["taskMetadata"]["TaskARN"]==arn:
                    emit({"kind":"CLOCK",**last})
            except (OSError,ValueError):
                emit({"kind":"CLOCK_GAP","taskArn":arn})
