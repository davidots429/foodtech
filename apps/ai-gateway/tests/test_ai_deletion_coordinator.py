import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4
from foodtech_ai_gateway.ai_deletion_coordinator import AiDeletionCoordinator
from foodtech_ai_gateway.ai_deletion_recovery import AiDeletionRecovery
from test_tenant_inventory_capture import Progress


class AiCoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.source=object();self.progress=Progress();self.cipher=object()
        self.capture=SimpleNamespace(source_table=self.source,progress_store=self.progress,cipher=self.cipher,
            _load=lambda s,r,d:self.progress.load_checkpoint(cipher=self.cipher,subject=s,request_id=r,domain=d),
            _json=json.loads,capture_page=Mock(return_value={'complete':True,'count':2}),
            partitions=lambda **kw:iter([SimpleNamespace(partition='EXEC#one'),SimpleNamespace(partition='CREDENTIAL#one')]))
        self.worker=SimpleNamespace(capture=self.capture,progress_store=self.progress,cipher=self.cipher,source_table=self.source,
                                    run_page=Mock(return_value={'state':'VERIFYING'}))
        self.observer=SimpleNamespace(capture=self.capture,progress_store=self.progress,source_table=self.source,
                                      observe=Mock(side_effect=[{'observation':'BLOCKED'},{'observation':'CLEAR_OBSERVED'}]))
        self.credentials=SimpleNamespace(capture=self.capture,progress_store=self.progress,cipher=self.cipher,source_table=self.source,
                                          observe_readiness=Mock(return_value={'observation':'CLEAR_OBSERVED'}))
        self.coordinator=AiDeletionCoordinator(capture=self.capture,worker=self.worker,observer=self.observer,credentials=self.credentials)
        self.scope={'subject':str(uuid4()),'request_id':str(uuid4())}

    def test_observed_clear_is_not_writer_quiescence_proof(self):
        self.assertEqual(self.coordinator.step(**self.scope),{'phase':'QUIESCENCE'})
        self.assertEqual(self.coordinator.step(**self.scope),{'phase':'QUIESCENCE','writer_quiescence_required':True,'execution_blocked':True})
        self.assertEqual(self.coordinator.step(**self.scope),{'phase':'QUIESCENCE','writer_quiescence_required':True,'execution_blocked':False})
        self.worker.run_page.assert_not_called();self.credentials.observe_readiness.assert_not_called()

    def test_verified_fence_prepares_fresh_targets_without_authorizing_cleanup(self):
        from foodtech_ai_gateway.legacy_tenant_inventory import InventoryPage

        self.source = SimpleNamespace(name='ai-registry', table_arn='arn:aws:dynamodb:ap-southeast-2:123456789012:table/ai-registry')
        self.cipher = SimpleNamespace(source_table_arn=self.source.table_arn)
        self.capture.cipher = self.worker.cipher = self.credentials.cipher = self.cipher
        self.capture.source_table = self.worker.source_table = self.observer.source_table = self.credentials.source_table = self.source
        verified = SimpleNamespace(registry_version=3, policy_version='withdrawal-7d-v1', verification_digest='a' * 64)
        fence = SimpleNamespace(store=self.progress, held=Mock(return_value=True), snapshot=Mock(return_value=verified))
        coordinator = AiDeletionCoordinator(capture=self.capture, worker=self.worker, observer=self.observer,
                                            credentials=self.credentials, writer_fence=fence)
        self.assertEqual(coordinator.step(**self.scope), {'phase': 'QUIESCENCE'})
        with patch('foodtech_ai_gateway.tenant_inventory_capture.scan_registry_partitions',
                   return_value=InventoryPage(('CONSENT#fresh',), None, 1)), \
             patch.object(coordinator.fenced_observer, 'observe', return_value={'observation': 'BLOCKED'}) as observe:
            self.assertEqual(coordinator.step(**self.scope), {
                'phase': 'FENCED_INVENTORY', 'inventory_complete': True, 'execution_blocked': True,
            })
        observe.assert_called_once_with(**self.scope)
        self.assertEqual([p.partition for p in coordinator.fenced_inventory.partitions(**self.scope)],
                         ['CONSENT#fresh'])
        self.worker.run_page.assert_not_called()
        self.credentials.observe_readiness.assert_not_called()

    def test_fenced_removal_is_guarded_by_locked_recovery_and_clear_execution_state(self):
        from foodtech_ai_gateway.legacy_tenant_inventory import RegistryDeletionFence

        fence = RegistryDeletionFence('progress', 3, 'withdrawal-7d-v1', 'a' * 64)
        self.coordinator.fenced_inventory = SimpleNamespace(scoped_fence=Mock(return_value=fence))
        self.coordinator.fenced_observer = SimpleNamespace(
            observe=Mock(side_effect=[{'observation': 'BLOCKED'}, {'observation': 'CLEAR_OBSERVED'}]))
        self.coordinator.fenced_worker = SimpleNamespace(run_page=Mock(return_value={'state': 'VERIFYING'}))

        def locked(**scope):
            self.assertEqual(scope['authenticated_subject'], self.scope['subject'])
            self.assertEqual(scope['request_id'], self.scope['request_id'])
            scope['action']('internal', 'locator')
            return {'status': 'DELETING'}

        recovery = SimpleNamespace(store=self.progress, use_locked=Mock(side_effect=locked))
        boundary = AiDeletionRecovery(recovery=recovery, coordinator=self.coordinator)
        request = {'authenticated_subject': self.scope['subject'], 'request_id': self.scope['request_id'], 'index': 0}
        with self.assertRaisesRegex(ValueError, 'executions are not clear'):
            boundary.remove_fenced_partition_page(**request)
        self.coordinator.fenced_worker.run_page.assert_not_called()
        self.assertEqual(boundary.remove_fenced_partition_page(**request), {'state': 'VERIFYING'})
        self.coordinator.fenced_worker.run_page.assert_called_once_with(**self.scope, index=0, limit=20, fence=fence)

    def test_previous_verifying_checkpoint_is_not_treated_as_quiescence(self):
        key=(self.scope['subject'],self.scope['request_id'],'AI_COORDINATOR')
        state={'schema':1,'phase':'VERIFYING','index':2,'total':2}
        self.progress.items[key]={'version':1,'state':'VERIFYING','checkpoint':json.dumps(state).encode()}
        result=self.coordinator.step(**self.scope)
        self.assertTrue(result['writer_quiescence_required'])
        self.worker.run_page.assert_not_called()

    def test_recovery_failure_does_not_run_deletion(self):
        self.progress.auth_table='auth';self.progress.registry_table='deletion-registry'
        recovery=SimpleNamespace(store=SimpleNamespace(auth_table='auth',registry_table='deletion-registry'),
                                 use_locked=Mock(side_effect=ValueError('lock unavailable')))
        boundary=AiDeletionRecovery(recovery=recovery,coordinator=self.coordinator)
        with self.assertRaises(ValueError):boundary.step(authenticated_subject=self.scope['subject'],request_id=self.scope['request_id'])
        self.capture.capture_page.assert_not_called();self.worker.run_page.assert_not_called()

    def test_dependencies_must_match(self):
        self.observer.source_table=object()
        with self.assertRaises(ValueError):AiDeletionCoordinator(capture=self.capture,worker=self.worker,
                                                                 observer=self.observer,credentials=self.credentials)


if __name__=='__main__':unittest.main()
