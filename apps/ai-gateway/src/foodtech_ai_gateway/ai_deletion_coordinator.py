"""Prepare a fenced AI inventory and remove an explicitly selected partition page.

The caller must stop legacy writers and reconcile external calls before any
mutation. CLEAR_OBSERVED is a point-in-time observation, not quiescence proof.
Credential deletion and all-store/backup verification remain separate.
"""
import json

from .credential_deletion_plan import CredentialDeletionPlan
from .execution_quiescence import ExecutionQuiescence
from .tenant_deletion_residual import TenantDeletionResidual
from .tenant_inventory_capture import TenantInventoryCapture
from .tenant_partition_worker import TenantPartitionWorker


class AiDeletionCoordinator:
    def __init__(self, *, capture, worker, observer, credentials, writer_fence=None):
        if worker.capture is not capture or observer.capture is not capture or credentials.capture is not capture or \
                any(component.progress_store is not capture.progress_store or component.source_table is not capture.source_table
                    for component in (worker,observer,credentials)) or \
                worker.cipher is not capture.cipher or credentials.cipher is not capture.cipher:
            raise ValueError('AI deletion dependencies do not match')
        self.capture,self.worker,self.observer,self.credentials=capture,worker,observer,credentials
        self.progress,self.cipher=capture.progress_store,capture.cipher
        self.fenced_inventory = self.fenced_observer = self.fenced_worker = None
        if writer_fence is not None:
            stores = {'source_table': capture.source_table, 'progress_store': self.progress, 'cipher': self.cipher}
            self.fenced_inventory = TenantInventoryCapture(**stores, writer_fence=writer_fence)
            self.fenced_observer = ExecutionQuiescence(**stores, capture=self.fenced_inventory)
            self.fenced_worker = TenantPartitionWorker(**stores, capture=self.fenced_inventory)

    def step(self, *, subject, request_id, limit=20):
        if type(limit) is not int or not 1 <= limit <= 100:raise ValueError('invalid AI deletion limit')
        scope={'subject':subject,'request_id':request_id,'domain':'AI_COORDINATOR'}
        saved=self.capture._load(subject,request_id,scope['domain'])
        if saved is None:
            data,version={'schema':1,'phase':'CAPTURE','index':0,'total':0},0
        else:
            data,version=self.capture._json(saved['checkpoint']),saved['version']
            if set(data)!={'schema','phase','index','total'} or type(data['schema']) is not int or data['schema']!=1 or \
                    data['phase'] not in {'CAPTURE','QUIESCENCE','PARTITIONS','CREDENTIALS','VERIFYING'} or \
                    type(data['index']) is not int or type(data['total']) is not int or \
                    not 0 <= data['index'] <= data['total'] < 10**12 or \
                    (data['phase']=='CAPTURE' and (data['index']!=0 or data['total']!=0)) or \
                    (data['phase']=='VERIFYING' and data['index']!=data['total']) or \
                    type(version) is not int or version < 1 or \
                    saved['state'] != ('VERIFYING' if data['phase']=='VERIFYING' else 'IN_PROGRESS'):
                raise ValueError('invalid AI coordinator checkpoint')
        phase=data['phase']
        if phase in {'QUIESCENCE','PARTITIONS','CREDENTIALS','VERIFYING'}:
            if self.fenced_inventory is not None:
                fence = self.fenced_inventory.writer_fence
                if fence.held(subject=subject, request_id=request_id):
                    return self._fenced_step(subject=subject, request_id=request_id, limit=limit)
            observation=self.observer.observe(subject=subject,request_id=request_id)
            if observation.get('observation') not in {'BLOCKED','CLEAR_OBSERVED'}:
                raise ValueError('invalid execution observation')
            return {'phase':'QUIESCENCE','writer_quiescence_required':True,
                    'execution_blocked':observation['observation']=='BLOCKED'}
        if phase=='CAPTURE':
            result=self.capture.capture_page(subject=subject,request_id=request_id,limit=limit)
            if result['complete']:data.update(phase='QUIESCENCE',total=result['count'])
        raw=json.dumps(data,ensure_ascii=True,sort_keys=True,separators=(',',':')).encode('ascii')
        self.progress.save_checkpoint(cipher=self.cipher,**scope,expected_version=version,
            state='VERIFYING' if data['phase']=='VERIFYING' else 'IN_PROGRESS',checkpoint=raw)
        return {'phase':data['phase']}


    def _fenced_step(self, *, subject, request_id, limit):
        scope = {'subject': subject, 'request_id': request_id}
        inventory = self.fenced_inventory
        domain = inventory._inventory_domain(**scope)
        result = inventory.capture_page(**scope, limit=limit)
        status = {'phase': 'FENCED_INVENTORY', 'inventory_complete': result['complete']}
        if result['complete']:
            observation = self.fenced_observer.observe(**scope)['observation']
            if observation not in {'BLOCKED', 'CLEAR_OBSERVED'}:
                raise ValueError('invalid execution observation')
            status['execution_blocked'] = observation == 'BLOCKED'
        inventory._require_same_domain(**scope, domain=domain)
        return status


    def remove_fenced_partition_page(self, *, subject, request_id, index, limit=20):
        """Require a fresh inventory and an exact fence in every deletion transaction."""
        scope = {'subject': subject, 'request_id': request_id}
        fence = self._require_clear_fence(**scope)
        return self.fenced_worker.run_page(**scope, index=index, limit=limit, fence=fence)

    def remove_fenced_credential_pair(self, *, subject, request_id, index):
        scope = {'subject': subject, 'request_id': request_id}
        fence = self._require_clear_fence(**scope)
        planner = CredentialDeletionPlan(capture=self.fenced_inventory, progress_store=self.progress, cipher=self.cipher,
                                         source_table=self.capture.source_table, vault_table=self.credentials.vault_table)
        return planner.remove_pair(**scope, index=index, fence=fence)

    def observe_fenced_residual(self, *, subject, request_id, start=0, limit=20):
        if self.fenced_inventory is None:
            raise ValueError('verified AI inventory required')
        observer = TenantDeletionResidual(capture=self.fenced_inventory, vault_table=self.credentials.vault_table)
        return observer.observe_slice(subject=subject, request_id=request_id, start=start, limit=limit)

    def _require_clear_fence(self, *, subject, request_id):
        if self.fenced_inventory is None:
            raise ValueError('verified AI inventory required')
        scope = {'subject': subject, 'request_id': request_id}
        fence = self.fenced_inventory.scoped_fence(**scope)
        if self.fenced_observer.observe(**scope)['observation'] != 'CLEAR_OBSERVED':
            raise ValueError('AI executions are not clear for deletion')
        return fence
