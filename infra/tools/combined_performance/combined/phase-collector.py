"""One Collector Task can admit one planned load phase and one real Jeyuk poll stream."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from importlib.util import module_from_spec,spec_from_file_location
from pathlib import Path
from threading import Event

P=Path(__file__).resolve().parent
S=spec_from_file_location("general_observer",P.parent/"standardization-timeline-20261205"/"collector-observer.py")
C=module_from_spec(S);S.loader.exec_module(C)
S=spec_from_file_location("jeyuk_poll_evidence",P/"jeyuk-poll-evidence.py")
J=module_from_spec(S);S.loader.exec_module(J)


def collect(*,run,phase,generic,make_ingestor,jeyuk_poller,jeyuk_observer,jeyuk_ingestor,now,sleep_until,emit):
    groups=sorted({r["device"] for r in generic})
    C.need(len(groups)==3 and len(generic)==phase["events"] and all(x["phase"]==phase["phase"] for x in generic)
           and len({r["rawSha256"] for r in generic})==len(generic),"wrong phase corpus")
    start, stop=phase["loadStartMs"], phase["renderObservationDeadlineMs"]
    C.need(now()<phase["mockStartMs"] and len(jeyuk_observer.entries)==30,"collector not ready before replay")
    stopped=Event()
    ingress_by_group={}
    for group in groups:
        rows={r["rawSha256"]:r for r in generic if r["device"]==group}
        ack={}

        def mk_detail(rows,ack):
            def detail(event,digest):
                receipt,request=ack.pop(event)
                emit({"kind":"GENERIC_INGRESS",**receipt,"requestId":request,
                      "sourceSha256":digest,"case":rows[digest]["event"],"phase":phase["phase"]})
            return detail

        def mk_sink(ack):
            return lambda receipt,request:ack.update({receipt["event"]:(receipt,request)})
        ing=make_ingestor()
        C.need(ing.table.name!="foodtech-data-flow-dev","shared data table is not a trial target")
        ingress_by_group[group]=C.CollectorObserver(ing,run,rows,now,lambda _:None,
                                  mk_sink(ack),allow_isolated=True,detail=mk_detail(rows,ack))

    def submit_one(row,received):
        if stopped.is_set() or now()>=stop:
            raise TimeoutError("collector work window closed")
        try:
            C.need(sha256(row["raw"].encode()).hexdigest()==row["rawSha256"],"planned bytes were changed")
            released=ingress_by_group[row["device"]].ingest(row["raw"],received_ms=received)
            C.need(len(released)==1 and released[0].sequence_status=="IN_ORDER","unexpected Collector resequencing")
        except Exception:
            stopped.set()
            raise

    def poll():
        try:
            cursor=0
            while now()<stop and not stopped.is_set():
                r=jeyuk_poller.poll_and_ingest(cursor,wait_seconds=4,observer=jeyuk_observer,ingestor=jeyuk_ingestor)
                cursor=r.next_cursor
                if r.complete:
                    C.need(cursor==30,"unexpected Jeyuk terminal cursor")
                    return
            raise TimeoutError("Jeyuk collector did not complete")
        except Exception:
            stopped.set()
            raise

    pools={n:ThreadPoolExecutor(max_workers=1) for n in groups}
    jexec=ThreadPoolExecutor(max_workers=1)
    try:
        jp=jexec.submit(poll)
        admitted=[]
        futures=[]
        for row in generic:
            at=start+row["offeredMicros"]//1000
            sleep_until(at)
            received=now()
            lag=phase["loadWindowMs"] if phase["phase"]=="burst" else 100
            C.need(not stopped.is_set() and at<=received<=at+lag and received<=start+phase["loadWindowMs"],
                   "real admitted input diverged from the scheduled load")
            admitted.append(received)
            futures.append(pools[row["device"]].submit(submit_one,row,received))
        for f in futures:
            f.result()
        jp.result()
        return {"phase":phase["phase"],"admitted":len(admitted),"firstAdmittedMs":admitted[0],
                "lastAdmittedMs":admitted[-1],"proof":"collector-admission timestamps only"}
    finally:
        stopped.set()
        for pool in [*pools.values(),jexec]:
            pool.shutdown(wait=True,cancel_futures=True)
