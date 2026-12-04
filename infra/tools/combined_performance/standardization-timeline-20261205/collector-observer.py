"""Synchronous trial-only entry gate around an unchanged DynamoOrderedIngestor."""
from hashlib import sha256
from math import inf,nextafter
import re
from uuid import UUID

def need(ok,msg):
    if not ok: raise ValueError(msg)

def uid(x):
    try:
        return type(x) is str and str(UUID(x))==x
    except (ValueError,AttributeError):
        return False

class CollectorObserver:
    """Only allow the reviewed synthetic payloads, emit a receipt after RAW+HOLD commit.

    The operator calls ingest at handoff of one complete payload from the
    synthetic transport. The receipt is scoped to that boundary, not to
    first network byte or queue acceptance.
    """
    def __init__(self,ingestor,run,payload_hashes,now_ms,clock_evidence,sink,*,allow_isolated=False,detail=None):
        allowed=ingestor.table.name=='foodtech-data-flow-dev' or (
            allow_isolated and re.fullmatch(r'FoodtechCombinedFoundation-dev-TrialTable-[A-Za-z0-9]+',ingestor.table.name))
        need(uid(run) and allowed and
             1<=len(payload_hashes)<=600 and len(set(payload_hashes))==len(payload_hashes) and
             all(type(h) is str and len(h)==64 and not set(h)-set('0123456789abcdef') for h in payload_hashes),
             'exact synthetic run and payloads required')
        self._ingestor,self._delegate=ingestor,ingestor.ddb
        self._run,self._permitted=run,frozenset(payload_hashes)
        self._clock,self._now,self._sink=clock_evidence,now_ms,sink
        self._detail=detail
        self._active=None
        self._attempted=set()
        self._ingestor.ddb=self

    def ingest(self,raw,*,received_ms=None):
        opened=self._now()
        observed=opened if received_ms is None else received_ms
        need(type(observed) is int and 0<observed<=opened and opened-observed<=80000 and type(raw) is str
             and self._active is None,'unqualified ingress')
        key=sha256(raw.encode()).hexdigest()
        need(key in self._permitted and key not in self._attempted,'foreign or previously attempted payload')
        self._attempted.add(key)
        self._active=(observed,key)
        try:
            return self._ingestor.ingest(raw,now=nextafter(observed/1000,inf))
        finally:
            self._active=None

    def __getattr__(self,k):
        return getattr(self._delegate,k)

    def transact_write_items(self,**kwargs):
        tx=kwargs['TransactItems']
        # Subsequent resequencer transactions retain their normal behaviour;
        # they never produce a collector ingress receipt.
        raw_puts=[y['Put'] for y in tx if 'Put' in y and
                  y['Put']['Item'].get('sk',{}).get('S','').startswith('RAW#')]
        if not raw_puts:
            return self._delegate.transact_write_items(**kwargs)
        need(self._active is not None and len(raw_puts)==1 and len(tx)==3,'unreviewed raw write')
        p,=raw_puts
        row=p['Item']
        event=row.get('ingestion_event_id',{}).get('S')
        raw=row.get('raw',{}).get('S')
        observed,digest=self._active
        need(uid(event) and type(raw) is str and sha256(raw.encode()).hexdigest()==digest and
             row.get('sk')=={'S':'RAW#'+event} and row.get('received_at_ms')=={'N':str(observed)} and
             row.get('provenance')=={'S':'SYNTHETIC'} and p['TableName']==self._ingestor.table.name and
             p.get('ConditionExpression')=='attribute_not_exists(pk)','raw receipt is not owned by ingress')
        holds=[q['Put'] for q in tx if 'Put' in q and q['Put']['Item'].get('sk',{}).get('S','').startswith('HOLD#')]
        updates=[q['Update'] for q in tx if 'Update' in q]
        need(len(holds)==len(updates)==1 and holds[0]['Item'].get('pk')==row['pk'] and
             holds[0]['Item'].get('ingestion_event_id')=={'S':event} and
             holds[0]['Item'].get('received_at_ms')=={'N':str(observed)} and
             updates[0]['Key']=={'pk':row['pk'],'sk':{'S':'SOURCE#REVISION'}},'ingest transaction shape changed')
        result=self._delegate.transact_write_items(**kwargs)
        meta=result.get('ResponseMetadata',{})
        need(meta.get('HTTPStatusCode')==200 and meta.get('RetryAttempts')==0 and bool(meta.get('RequestId')),
             'unverified ingress acknowledgement')
        self._sink({'run':self._run,'event':event,'boundary':'COLLECTOR_PAYLOAD_RECEIVED',
                    'provenance':'SYNTHETIC','observedMs':observed,
                    'clock':self._clock(observed)},meta['RequestId'])
        if self._detail is not None:
            self._detail(event, digest)
        return result
