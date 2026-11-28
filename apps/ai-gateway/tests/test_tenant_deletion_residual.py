import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from foodtech_ai_gateway.legacy_tenant_inventory import RegistryDeletionFence
from foodtech_ai_gateway.tenant_deletion_residual import TenantDeletionResidual
from foodtech_ai_gateway.tenant_inventory_capture import PartitionTarget


class ResidualTests(unittest.TestCase):
    def setUp(self):
        self.fence = RegistryDeletionFence('progress', 3, 'withdrawal-7d-v1', 'a' * 64)
        progress = SimpleNamespace(auth_table='auth', registry_table='deletion-registry',
                                   progress_table='progress', client=Mock())
        self.source = Mock()
        self.source.name = 'registry'
        self.source.query.return_value = {'Items': []}
        self.vault = Mock()
        self.vault.name = 'vault'
        self.vault.query.return_value = {'Items': []}
        self.capture = SimpleNamespace(source_table=self.source, progress_store=progress,
                                       scoped_fence=Mock(return_value=self.fence))
        self.capture.partitions = lambda **_: iter([PartitionTarget('EXEC#one'), PartitionTarget('CREDENTIAL#two')])
        self.residual = TenantDeletionResidual(capture=self.capture, vault_table=self.vault)
        self.scope = {'subject': str(uuid4()), 'request_id': str(uuid4()), 'limit': 1}

    def test_checks_both_stores_and_reports_vault_child_without_returning_a_key(self):
        self.vault.query.return_value = {'Items': [{'pk': 'CREDENTIAL#two', 'sk': 'OLD#ROW'}]}
        with patch('foodtech_ai_gateway.tenant_deletion_residual.observe_active_markers',
                   return_value='CLEAR') as active:
            self.assertEqual(self.residual.observe_slice(**self.scope, start=0),
                             {'checked_partitions': 1, 'next_index': 1, 'residual_found': False})
            self.vault.query.assert_not_called()
            result = self.residual.observe_slice(**self.scope, start=1)
        self.assertEqual(result, {'checked_partitions': 1, 'next_index': None, 'residual_found': True})
        self.assertEqual(active.call_count, 4)
        self.assertNotIn('CREDENTIAL#two', repr(result))
        for query in (self.source.query, self.vault.query):
            params = query.call_args.kwargs
            self.assertEqual(params['Limit'], 1)
            self.assertTrue(params['ConsistentRead'])
            self.assertEqual(params['ProjectionExpression'], 'pk, sk')

    def test_detects_active_marker_appearing_after_store_reads(self):
        with patch('foodtech_ai_gateway.tenant_deletion_residual.observe_active_markers',
                   side_effect=['CLEAR', 'PRESENT']):
            self.assertTrue(self.residual.observe_slice(**self.scope, start=0)['residual_found'])

    def test_malformed_range_or_moved_fence_never_reports_clear(self):
        with self.assertRaisesRegex(ValueError, 'beyond the inventory'):
            self.residual.observe_slice(**self.scope, start=2)
        self.source.query.return_value = {'Items': [{'pk': 'EXEC#foreign', 'sk': 'META'}]}
        with patch('foodtech_ai_gateway.tenant_deletion_residual.observe_active_markers', return_value='CLEAR'):
            with self.assertRaisesRegex(ValueError, 'different partition'):
                self.residual.observe_slice(**self.scope, start=0)
            self.source.query.return_value = {'Items': []}
            moved = RegistryDeletionFence('progress', 4, 'withdrawal-7d-v1', 'b' * 64)
            self.capture.scoped_fence.side_effect = [self.fence, moved]
            with self.assertRaisesRegex(ValueError, 'writer fence changed'):
                self.residual.observe_slice(**self.scope, start=0)
