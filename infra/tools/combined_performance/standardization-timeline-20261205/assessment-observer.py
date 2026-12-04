"""Trial-only observer for exact synthetic assessment transaction acknowledgements."""
from uuid import UUID
import re

def valid_uuid(x):
    try:
        return type(x) is str and str(UUID(x))==x
    except (ValueError,AttributeError):
        return False

class AssessmentObserver:
    def __init__(self,client,table,run,events,now_ms,clock_evidence,sink,*,allow_isolated=False):
        allowed=table=='foodtech-data-flow-dev' or (allow_isolated and re.fullmatch(r'FoodtechCombinedFoundation-dev-TrialTable-[A-Za-z0-9]+',table))
        if not allowed or not valid_uuid(run) or not 1<=len(events)<=600 or not all(valid_uuid(x) for x in events):
            raise ValueError('exact bounded synthetic scope required')
        self._client,self._table,self._run,self._events=client,table,run,frozenset(events)
        self._now,self._clock,self._sink=now_ms,clock_evidence,sink
        self._seen=set()
    def __getattr__(self,k):
        return getattr(self._client,k)
    def transact_write_items(self,**kwargs):
        assessed=[]
        for item in kwargs['TransactItems']:
            p=item.get('Put')
            if not p or p['TableName']!=self._table:
                continue
            row=p['Item']
            if row.get('sk')=={'S':'ASSESSMENT#v1'}:
                if p.get('ConditionExpression')!='attribute_not_exists(pk)':
                    raise ValueError('assessment is not insert-only')
                assessed.append(row)
        if not assessed:
            return self._client.transact_write_items(**kwargs)
        if len(assessed)!=1:
            raise ValueError('unexpected assessment transaction footprint')
        row,=assessed
        event=row.get('ingestion_event_id',{}).get('S')
        quality=row.get('quality_status',{}).get('S')
        if event not in self._events or event in self._seen or row.get('pk')!={'S':f'EVENT#{event}'} or \
                row.get('provenance')!={'S':'SYNTHETIC'} or quality not in ('VALID','WARNING','QUARANTINED'):
            raise ValueError('assessment outside approved synthetic scope')
        sent=self._now()
        response=self._client.transact_write_items(**kwargs)
        ack=self._now()
        meta=response.get('ResponseMetadata',{})
        if meta.get('HTTPStatusCode')!=200 or meta.get('RetryAttempts')!=0 or not meta.get('RequestId') or ack<sent:
            raise ValueError('unverified assessment transaction acknowledgement')
        self._seen.add(event)
        self._sink({'run':self._run,'event':event,'boundary':'ASSESSMENT_TRANSACTION',
                    'acknowledged':True,'fresh':True,'quality':quality,'sentMs':sent,'ackMs':ack,
                    'clock':self._clock(sent,ack)},meta['RequestId'])
        return response
