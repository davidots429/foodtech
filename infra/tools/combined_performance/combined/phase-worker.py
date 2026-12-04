"""Bounded per-phase Worker gate. Inject the actual app Worker and its SDK clients."""
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from uuid import UUID

HERE=Path(__file__).resolve().parent
T=HERE.parent/"standardization-timeline-20261205"


def load(name,path):
    s=spec_from_file_location(name,path)
    m=module_from_spec(s);s.loader.exec_module(m)
    return m


J=load("jeyuk_phase_observer",HERE/"jeyuk-observer.py")
A=load("generic_phase_observer",T/"assessment-observer.py")


class RawBinding:
    def __init__(self,table,reference,eligible,seen):
        self.table,self.reference,self.eligible,self.seen=table,reference,eligible,seen
        self.accepted=None
    def __getattr__(self,k):
        return getattr(self.table,k)
    def get_item(self,**kwargs):
        key=kwargs["Key"]
        if key=={"pk":"EVENT#"+self.reference["ingestion_event_id"],"sk":"ASSESSMENT#v1"}:
            out=self.table.get_item(**kwargs)
            J.need(not out.get("Item"),"generic assessment already exists or has ambiguous status")
            return out
        if not key["sk"].startswith("RAW#"):
            return self.table.get_item(**kwargs)
        J.need(kwargs.get("ConsistentRead") is True and key=={"pk":self.reference["pk"],"sk":self.reference["raw_sk"]},
               "foreign raw read")
        out=self.table.get_item(**kwargs)
        item=out.get("Item",{})
        raw=item.get("raw")
        J.need(isinstance(raw,str) and item.get("provenance")=="SYNTHETIC"
               and item.get("ingestion_event_id")==self.reference["ingestion_event_id"],"wrong raw item")
        digest=sha256(raw.encode()).hexdigest()
        row=self.eligible.get(digest)
        J.need(row is not None and digest not in self.seen and row["pk"]==item.get("pk")==key["pk"] and item.get("sk")==key["sk"]
               and row["second"]==item.get("sequence_number") and self.accepted is None,"raw not from reviewed phase")
        self.accepted=row
        return out


class AbsentBinding:
    def __init__(self,table,reference):
        self.table,self.pk=table,reference["pk"]
    def get_item(self,**kwargs):
        J.need(kwargs.get("ConsistentRead") is True and kwargs.get("Key")=={"pk":self.pk,"sk":"BINDING"},
               "unexpected generic job store access")
        result=self.table.get_item(**kwargs)
        J.need(not result.get("Item"),"generic source unexpectedly has a job binding")
        return result


class PhaseWorker:
    """Only one phase per process. Do not acknowledge unmeasured or foreign messages."""
    def __init__(self,*,worker,run,phase,generic,jeyuk,data_table,now,emit):
        J.need(str(UUID(run))==run and UUID(run).version==4 and phase in ("normal","sustained","burst")
               and len(generic)=={"normal":130,"sustained":260,"burst":100}[phase] and len(jeyuk)==30
               and worker.table.name==data_table and data_table!="foodtech-data-flow-dev","unqualified phase")
        self.worker,self.run,self.phase,self.now,self.emit=worker,run,phase,now,emit
        self.eligible={r["rawSha256"]:r for r in generic}
        self.allowed_pk={r["pk"] for r in generic}
        self.seen_hashes=set()
        self.seen_events=set()
        self.seen_jeyuk=set()
        J.need(len(self.eligible)==len(generic) and all(x["phase"]==phase for x in generic)
              and all(r["fixture"]==f"ft-combined-{run}-{phase}" for r in jeyuk),"invalid phase ownership")
        self.jeyuk=J.JeyukReceipts(run,jeyuk,now,lambda r:emit({"kind":"JEYUK_DDB",**r}),data_table=data_table)
        self.jeyuk.attach_worker(worker.jeyuk_processor)
        self.jeyuk.attach_bridge(worker.jeyuk_job_bridge)
        self.original=worker.process
        worker.process=self.process

    def process(self,reference):
        if reference.get("profile_id")=="mockprofile-110":
            fixture,second=reference.get("fixture_id"),reference.get("second")
            J.need(set(reference)=={"profile_id","pk","raw_sk","fixture_id","second"}
                   and type(second) is int and (fixture,second) in self.jeyuk.entries
                   and (fixture,second) not in self.seen_jeyuk and reference["pk"]==f"JEYUK#{fixture}"
                   and reference["raw_sk"]==f"RAW#{second:06d}","unapproved Jeyuk message")
            result=self.jeyuk.process(self.worker.jeyuk_processor,reference)
            J.need(result.get("replayed") is False,"uncertain or repeated Jeyuk assessment")
            result["job_result"]=self.jeyuk.bridge(self.worker.jeyuk_job_bridge,result)
            J.need(result["job_result"] in ("NORMAL","WARNING","FAILED","INSUFFICIENT_DATA"),"unqualified job result")
            self.seen_jeyuk.add((fixture,second))
            return result
        event=reference.get("ingestion_event_id")
        J.need(set(reference)=={"ingestion_event_id","pk","raw_sk","sequence_status","gap_before"}
               and J.scoped_uuid(event) and event not in self.seen_events and reference["raw_sk"]=="RAW#"+event
               and reference["sequence_status"]=="IN_ORDER" and reference["gap_before"]==[]
               and reference["pk"] in self.allowed_pk,"unapproved generic message")
        table,client=self.worker.table,self.worker.ddb
        J.need(self.worker.process_bridge is not None,"job boundary guard unavailable")
        jobs=self.worker.process_bridge.table
        binding=RawBinding(table,reference,self.eligible,self.seen_hashes)
        output=[]
        tap=A.AssessmentObserver(client,table.name,self.run,[event],self.now,lambda *_:None,
                                 lambda r,request:output.append((r,request)), allow_isolated=True)
        self.worker.table,self.worker.ddb=binding,tap
        self.worker.process_bridge.table=AbsentBinding(jobs,reference)
        try:
            result=self.original(reference)
        finally:
            self.worker.table,self.worker.ddb=table,client
            self.worker.process_bridge.table=jobs
        row=binding.accepted
        J.need(row is not None and row["rawSha256"] not in self.seen_hashes and len(output)==1
               and result["dedup_status"]=="UNIQUE" and result["quality_status"]==row["quality"]
               and result["replayed"] is False and result["process_result"] in ("UNBOUND","SKIPPED_QUALITY","DEVICE_NOT_RUNNING"),
               "generic result did not match the frozen source")
        event_receipt,request=output[0]
        self.emit({"kind":"GENERIC_DDB",**event_receipt,"requestId":request,
                   "sourceSha256":row["rawSha256"],"case":row["event"],"phase":self.phase})
        self.seen_hashes.add(row["rawSha256"])
        self.seen_events.add(event)
        return result

    def pass_until(self, end, *, max_receives=300):
        limit=len(self.eligible)+len(self.jeyuk.entries)
        J.need(type(end) is int and self.now()<end<=self.now()+80000 and type(max_receives) is int
               and 1<=max_receives<=300,"invalid worker window")
        for n in range(1,max_receives+1):
            completed=len(self.seen_events)+len(self.seen_jeyuk)
            if completed==limit or self.now()>=end:
                break
            self.worker.run_once(min(10,limit-completed))
        completed=len(self.seen_events)+len(self.seen_jeyuk)
        return {"phase":self.phase,"count":completed,"expected":limit,"status":"COMPLETE" if completed==limit else "INCOMPLETE",
                "receiveUpperBound":n,"provesTiming":False}
