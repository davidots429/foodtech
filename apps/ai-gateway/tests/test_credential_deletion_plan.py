import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from foodtech_ai_gateway.credential_deletion_plan import CredentialDeletionPlan
from foodtech_ai_gateway.legacy_tenant_inventory import RegistryDeletionFence, VaultLocation


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.source = SimpleNamespace(name='registry')
        self.vault = SimpleNamespace(name='vault', table_arn='arn:aws:dynamodb:ap-southeast-2:123456789012:table/vault')
        self.progress = Mock(auth_table='auth', registry_table='deletion-registry', progress_table='progress')
        self.progress.load_checkpoint.return_value = None
        self.progress.save_checkpoint.return_value = 1
        self.cipher = SimpleNamespace(source_table_arn='arn:aws:dynamodb:ap-southeast-2:123456789012:table/registry')
        self.capture = SimpleNamespace(source_table=self.source, progress_store=self.progress, cipher=self.cipher,
            partitions=lambda **kw: iter([SimpleNamespace(partition='CREDENTIAL#key')]))
        self.planner = CredentialDeletionPlan(capture=self.capture, progress_store=self.progress, cipher=self.cipher,
                                               source_table=self.source, vault_table=self.vault)
        self.scope = {'subject': str(uuid4()), 'request_id': str(uuid4()), 'index': 0}

    def test_deletion_registry_cannot_be_used_as_vault(self):
        wrong = SimpleNamespace(name='deletion-registry')
        with self.assertRaises(ValueError):
            CredentialDeletionPlan(capture=self.capture,progress_store=self.progress,cipher=self.cipher,
                                   source_table=self.source,vault_table=wrong)

    def test_prepare_persists_secret_target_only_inside_checkpoint(self):
        location = VaultLocation({'pk': 'CREDENTIAL#key', 'sk': 'META'}, 'private-pseudonym')
        with patch('foodtech_ai_gateway.credential_deletion_plan.resolve_credential_vault', return_value=location):
            result = self.planner.prepare(**self.scope)
        self.assertEqual(result, {'index': 0, 'state': 'PREPARED', 'version': 1})
        self.assertNotIn('private-pseudonym', repr(result))
        checkpoint = self.progress.save_checkpoint.call_args.kwargs['checkpoint']
        self.progress.load_checkpoint.return_value = {'state': 'IN_PROGRESS', 'version': 1, 'checkpoint': checkpoint}
        with patch('foodtech_ai_gateway.credential_deletion_plan.resolve_credential_vault') as resolve:
            self.assertEqual(self.planner.prepare(**self.scope), result)
            resolve.assert_not_called()
        self.vault.table_arn = self.vault.table_arn.replace('/vault', '/other')
        with self.assertRaises(ValueError):
            self.planner.prepare(**self.scope)

    def test_readiness_rechecks_metadata_and_never_authorizes_deletion(self):
        location = VaultLocation({'pk': 'CREDENTIAL#key', 'sk': 'META'}, 'private-pseudonym')
        observer = SimpleNamespace(capture=self.capture, progress_store=self.progress, source_table=self.source,
                                   observe=Mock(return_value={'observation': 'BLOCKED', 'reason': 'ACTIVE_MARKER'}))
        with patch('foodtech_ai_gateway.credential_deletion_plan.resolve_credential_vault', return_value=location):
            self.planner.prepare(**self.scope)
            payload = self.progress.save_checkpoint.call_args.kwargs['checkpoint']
            self.progress.load_checkpoint.return_value = {'state': 'IN_PROGRESS', 'version': 1, 'checkpoint': payload}
            result = self.planner.observe_readiness(observer=observer, **self.scope)
        self.assertEqual(result, {'index': 0, 'observation': 'BLOCKED'})
        changed = VaultLocation(location.key, 'changed-pseudonym')
        with patch('foodtech_ai_gateway.credential_deletion_plan.resolve_credential_vault', return_value=changed):
            with self.assertRaises(ValueError):
                self.planner.observe_readiness(observer=observer, **self.scope)

    def test_metadata_change_during_execution_observation_is_rejected(self):
        original = VaultLocation({'pk': 'CREDENTIAL#key', 'sk': 'META'}, 'first')
        changed = VaultLocation(original.key, 'changed')
        observer = SimpleNamespace(capture=self.capture, progress_store=self.progress, source_table=self.source,
                                   observe=Mock(return_value={'observation': 'CLEAR_OBSERVED'}))
        with patch('foodtech_ai_gateway.credential_deletion_plan.resolve_credential_vault', return_value=original):
            self.planner.prepare(**self.scope)
        payload = self.progress.save_checkpoint.call_args.kwargs['checkpoint']
        self.progress.load_checkpoint.return_value = {'state': 'IN_PROGRESS', 'version': 1, 'checkpoint': payload}
        with patch('foodtech_ai_gateway.credential_deletion_plan.resolve_credential_vault', side_effect=[original, changed]):
            with self.assertRaises(ValueError):
                self.planner.observe_readiness(observer=observer, **self.scope)

    def test_fenced_pair_recovers_after_lost_delete_response(self):
        fence = RegistryDeletionFence('progress', 3, 'withdrawal-7d-v1', 'a' * 64)
        self.capture.scoped_fence = Mock(return_value=fence)
        self.progress.client.transact_get_items.return_value = {'Responses': [{}, {}]}
        location = VaultLocation({'pk': 'CREDENTIAL#key', 'sk': 'META'}, 'private-pseudonym')

        with patch('foodtech_ai_gateway.credential_deletion_plan.resolve_credential_vault',
                   return_value=location) as resolve, \
             patch('foodtech_ai_gateway.credential_deletion_plan.delete_credential_pair') as delete:
            delete.side_effect = [TimeoutError('transaction response lost'), None]
            with self.assertRaises(TimeoutError):
                self.planner.remove_pair(**self.scope, fence=fence)
            setup = self.progress.save_checkpoint.call_args.kwargs
            self.assertEqual(setup['domain'], f'AI_CRED_{fence.binding}_000000000000')
            self.assertEqual(setup['expected_version'], 0)

            self.progress.load_checkpoint.return_value = {'state': 'IN_PROGRESS', 'version': 1,
                                                          'checkpoint': setup['checkpoint']}
            self.progress.save_checkpoint.return_value = 2
            result = self.planner.remove_pair(**self.scope, fence=fence)
            self.assertEqual(result, {'index': 0, 'state': 'VERIFYING', 'version': 2})
            self.assertEqual(delete.call_args.kwargs['location'], location)
            self.assertIs(delete.call_args.kwargs['fence'], fence)
            proof = self.progress.client.transact_get_items.call_args.kwargs['TransactItems']
            self.assertEqual([(item['Get']['TableName'], item['Get']['ProjectionExpression']) for item in proof],
                             [('registry', 'pk'), ('vault', 'pk')])

            self.progress.load_checkpoint.return_value.update(state='VERIFYING', version=2)
            self.progress.client.transact_get_items.return_value = {'Responses': [None, {'Item': {}}]}
            self.assertEqual(self.planner.remove_pair(**self.scope, fence=fence), result)
            self.assertNotIn('private-pseudonym', repr(result))
            self.assertEqual(delete.call_count, 2)
            resolve.assert_called_once()

    def test_credential_verification_requires_both_items_absent_under_current_fence(self):
        fence = RegistryDeletionFence('progress', 3, 'withdrawal-7d-v1', 'a' * 64)
        self.capture.scoped_fence = Mock(return_value=fence)
        checkpoint = json.dumps({'schema': 1, 'partition': 'CREDENTIAL#key', 'vault_arn': self.vault.table_arn,
                                 'tenant_pseudonym': 'private-pseudonym'}).encode()
        self.progress.load_checkpoint.return_value = {'state': 'IN_PROGRESS', 'version': 1, 'checkpoint': checkpoint}
        self.progress.client.transact_get_items.return_value = {'Responses': [{}, {'Item': {'pk': {'S': 'CREDENTIAL#key'}}}]}
        with patch('foodtech_ai_gateway.credential_deletion_plan.delete_credential_pair') as delete:
            with self.assertRaisesRegex(ValueError, 'absence could not be verified'):
                self.planner.remove_pair(**self.scope, fence=fence)
            delete.assert_called_once()
            self.capture.scoped_fence.return_value = RegistryDeletionFence('progress', 4, 'withdrawal-7d-v1', 'b' * 64)
            with self.assertRaisesRegex(ValueError, 'matching AI inventory writer fence'):
                self.planner.remove_pair(**self.scope, fence=fence)
            delete.assert_called_once()
        self.progress.save_checkpoint.assert_not_called()

    def test_invalid_or_changed_metadata_cannot_create_plan(self):
        with patch('foodtech_ai_gateway.credential_deletion_plan.resolve_credential_vault', side_effect=ValueError('mismatch')):
            with self.assertRaises(ValueError):
                self.planner.prepare(**self.scope)
        self.progress.save_checkpoint.assert_not_called()
        self.progress.load_checkpoint.return_value = {'state': 'IN_PROGRESS', 'version': 1, 'checkpoint': json.dumps(
            {'schema': 1, 'partition': 'CREDENTIAL#other', 'vault_arn': self.vault.table_arn,
             'tenant_pseudonym': 'x'}).encode()}
        with self.assertRaises(ValueError):
            self.planner.prepare(**self.scope)


if __name__ == '__main__':
    unittest.main()
