"""Trial-only observers for the real Jeyuk AWS transaction shapes, not generic RAW/ASSESSMENT#v1."""
from contextlib import contextmanager
from hashlib import sha256
import re
from uuid import UUID

from boto3.dynamodb.types import TypeDeserializer
from foodtech_contracts.jeyuk_mock import decode_jeyuk_mock_sample

DS=TypeDeserializer()


def need(ok, reason):
    if not ok: raise ValueError(reason)


def scoped_uuid(x):
    try:return isinstance(x,str) and str(UUID(x))==x
    except (ValueError, AttributeError):return False


def plain(x):
    if isinstance(x.get('pk'),dict):return {k:DS.deserialize(v) for k,v in x.items()}
    return x


def content_hash(raw):return sha256(raw.encode('utf-8')).hexdigest()


class Tap:
    def __init__(self, client, owner, phase):
        self.client,self.o,self.phase=client,owner,phase

    def __getattr__(self,k):return getattr(self.client,k)

    def transact_write_items(self, **kw):
        return self.o.commit(self.client,self.phase,kw)


class ReadTap:
    def __init__(self, table, owner):self.table,self.o=table,owner
    def __getattr__(self,k):return getattr(self.table,k)

    def get_item(self, **kw):
        obs=self.o.require_active('assessment')
        key=kw.get('Key',{})
        if key.get('sk','').startswith('RAW#'):
            need(kw.get('ConsistentRead') is True and key=={'pk':obs['pk'],'sk':obs['rawSk']},'unreviewed source get')
            out=self.table.get_item(**kw)
            row=out.get('Item',{}); raw=row.get('raw')
            need(isinstance(raw,str) and content_hash(raw)==obs['rawSha256'] and row.get('pk')==obs['pk']
                 and row.get('sk')==obs['rawSk'] and row.get('provenance')=='SYNTHETIC','wrong source bytes')
            obs['readSource']=True
            return out
        return self.table.get_item(**kw)


class JeyukReceipts:
    """One object per trial runner/worker, with no environment-wide hooks."""
    def __init__(self,run,manifest,now,sink,*,data_table='foodtech-data-flow-dev'):
        need(scoped_uuid(run) and 1<=len(manifest)<=90,'unqualified trial manifest')
        self.run,self.entries,self.now,self.sink=run,{},now,sink
        need(data_table=='foodtech-data-flow-dev' or re.fullmatch(r'FoodtechCombinedFoundation-dev-TrialTable-[A-Za-z0-9]+',data_table),
             'foreign trial data table')
        self.data_table=data_table
        self.active=None
        self.finished=set()
        for x in manifest:
            need(set(x)=={'event','fixture','second','rawSha256','job','owner'} and scoped_uuid(x['event']) and scoped_uuid(x['job'])
                 and scoped_uuid(x['owner']) and re.fullmatch(r'[a-z0-9-]{3,80}',x['fixture']) and type(x['second']) is int and x['second']>=1
                 and re.fullmatch(r'[0-9a-f]{64}',x['rawSha256']),'invalid fixture binding')
            key=(x['fixture'],x['second']);need(key not in self.entries and all(y['event']!=x['event'] for y in self.entries.values()),'duplicate fixture or event')
            self.entries[key]=dict(x)

    @contextmanager
    def enter(self,phase,fixture,second):
        need(self.active is None and (fixture,second) in self.entries and phase in ('ingress','assessment','job'),'foreign or concurrent trial call')
        row=self.entries[(fixture,second)]
        self.active={**row,'phase':phase,'observedMs':self.now(),'pk':f'JEYUK#{fixture}',
                     'rawSk':f'RAW#{second:06d}','assessmentSk':f'ASSESSMENT#{second:06d}',
                     'attempted':False,'readSource':False}
        try:yield self.active
        finally:self.active=None

    def require_active(self,phase):
        need(self.active is not None and self.active['phase']==phase,'missing reviewed timestamp boundary')
        return self.active

    def attach_collector(self,ingestor):
        need(ingestor.table.name==self.data_table,'foreign collector table')
        ingestor.table.meta.client=Tap(ingestor.table.meta.client,self,'ingress')
        return ingestor

    def attach_worker(self,worker):
        need(worker.table.name==self.data_table,'foreign worker table')
        worker.table=ReadTap(worker.table,self)
        worker.ddb=Tap(worker.ddb,self,'assessment')
        return worker

    def attach_bridge(self,bridge):
        need(bridge.table.name=='foodtech-cooking-jobs-dev' and bridge.auth_table_name=='foodtech-auth-sessions-dev','foreign job or principal table')
        bridge.client=Tap(bridge.client,self,'job')
        return bridge

    def ingest(self,ingestor,raw,*,received_ms=None):
        opened=self.now()
        need(received_ms is None or (type(received_ms) is int and 0<received_ms<=opened),'invalid batch receipt time')
        start=opened if received_ms is None else received_ms
        sample=decode_jeyuk_mock_sample(raw)
        with self.enter('ingress',sample.fixture_id,sample.second) as o:
            o['observedMs']=start
            need(content_hash(raw)==o['rawSha256'],'frozen payload differs')
            return ingestor.ingest(raw)

    def process(self,worker,ref):
        with self.enter('assessment',ref['fixture_id'],ref['second']):return worker.process(ref)

    def bridge(self,processor,result):
        with self.enter('job',result['fixture_id'],result['second']):return processor.apply(result)

    def commit(self,delegate,phase,kw):
        o=self.require_active(phase); token=(phase,o['event'])
        need(not o['attempted'] and token not in self.finished,'repeat or ambiguous measurement write')
        ops=kw['TransactItems']; version=None
        puts=[(x['Put']['TableName'],plain(x['Put']['Item'])) for x in ops if 'Put' in x]
        if phase=='ingress':
            need(len(ops)==2 and len(puts)==1 and ops[0]['Put']['ConditionExpression']=='attribute_not_exists(pk)','unexpected raw transaction')
            name,raw=puts[0]; rev=ops[1]['Update']
            need(name==rev['TableName']==self.data_table and rev['Key']=={'pk':o['pk'],'sk':'SOURCE#REVISION'}
                 and raw['pk']==o['pk'] and raw['sk']==o['rawSk'] and raw['fixture_id']==o['fixture']
                 and raw['second']==o['second'] and raw['provenance']=='SYNTHETIC' and content_hash(raw['raw'])==o['rawSha256'],'bad raw binding')
        elif phase=='assessment':
            need(len(ops)==len(puts)==2 and o['readSource'] and ops[0]['Put']['ConditionExpression']=='attribute_not_exists(pk)','unexpected assessment transaction')
            ((an,a),(sn,s))=puts
            need(an==sn==self.data_table and a['pk']==s['pk']==o['pk'] and a['sk']==o['assessmentSk'] and s['sk']=='STATE'
                 and a['fixture_id']==o['fixture'] and a['second']==s['last_second']==o['second']
                 and a['raw_sk']==o['rawSk'] and a['provenance']=='SYNTHETIC','bad assessment binding')
        else:
            need(len(ops) in (3,4) and len(puts)==len(ops)-1,'unexpected JOB/META transaction')
            a,ev=[item for name,item in puts[:2] if name=='foodtech-cooking-jobs-dev']
            expected=f"SCOPE#USER#{o['owner']}#JOB#{o['job']}"; job=a['process_assessment']; check=ops[-1]['ConditionCheck']
            need(a['pk']==ev['pk']==expected and a['sk']=='META' and a['job_id']==o['job'] and a['owner_subject']==o['owner']
                 and ev['sk']==f"EVENT#JEYUK#{o['second']:06d}" and job['second']==o['second']
                 and ev['source_assessment_pk']==job['source_assessment_pk']==o['pk'] and ev['source_assessment_sk']==job['source_assessment_sk']==o['assessmentSk']
                 and check['TableName']=='foodtech-auth-sessions-dev' and plain(check['Key'])=={'pk':f"USER#{o['owner']}"},'bad display binding')
            version=int(a['version']); need(version==a['version'] and version>1,'invalid scoped job version')
        o['attempted']=True
        sent=self.now(); reply=delegate.transact_write_items(**kw); ack=self.now()
        meta=reply.get('ResponseMetadata',{}); rid=meta.get('RequestId')
        need(meta.get('HTTPStatusCode')==200 and meta.get('RetryAttempts')==0 and isinstance(rid,str) and rid and sent<=ack,'ambiguous AWS receipt')
        self.finished.add(token)
        self.sink({'run':self.run,'event':o['event'],'fixture':o['fixture'],'rawSha256':o['rawSha256'],'second':o['second'],
                   'stage':phase,'requestId':rid,'observedMs':o['observedMs'],'sentMs':sent,'ackMs':ack,
                   'job':o['job'] if version is not None else None,'jobVersion':version})
        return reply
