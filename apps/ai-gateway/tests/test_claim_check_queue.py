import json
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

from aws_cryptographic_material_providers.mpl import AwsCryptographicMaterialProviders
from aws_cryptographic_material_providers.mpl.config import MaterialProvidersConfig
from aws_cryptographic_material_providers.mpl.models import AesWrappingAlg, CreateRawAesKeyringInput
from botocore.exceptions import ClientError

from foodtech_ai_gateway.claim_check import ClaimCipher, ClaimReference, EncryptedClaim
from foodtech_ai_gateway.claim_check_queue import ClaimCheckQueue, ClaimConflict, DynamoClaimStore
from foodtech_ai_gateway.external_claim_worker import ExternalClaimWorker
from foodtech_ai_gateway.external_flow import FIXTURE_PROMPT
from foodtech_ai_gateway.registry import DynamoRegistry


def reference(target=5):
    return ClaimReference.start(job_id=str(uuid4()), attempt_id=str(uuid4()), tenant_pseudonym='psn.job.fixture',
                                now=1000, performance_target_seconds=target)


class ClaimEncryptionTests(unittest.TestCase):
    def test_metadata_only_pointer_and_strict_expiry(self):
        claim = reference(40)
        self.assertEqual(claim.expires_at, 1300)
        body = claim.queue_body()
        values = json.loads(body)
        self.assertEqual(set(values), {'job_id', 'attempt_id', 'tenant_pseudonym', 'expires_at'})
        self.assertEqual(ClaimReference.from_queue_body(body), claim)
        for invalid in (body.replace('{', '{"job_id":"duplicate",', 1),
                        json.dumps({**values, 'prompt': 'not for SQS'}),
                        json.dumps({**values, 'expires_at': True}), '[1]'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                ClaimReference.from_queue_body(invalid)
        self.assertEqual(reference().expires_at, 1050)

    def test_committed_envelope_binds_attempt_expiry_policy_and_wrapped_key(self):
        providers = AwsCryptographicMaterialProviders(config=MaterialProvidersConfig())
        keyring = providers.create_raw_aes_keyring(input=CreateRawAesKeyringInput(
            key_namespace='test-claims', key_name='test-only', wrapping_key=bytes(range(32)),
            wrapping_alg=AesWrappingAlg.ALG_AES256_GCM_IV12_TAG16))
        cipher = ClaimCipher(kms_client=object(), key_arn='arn:aws:kms:ap-southeast-2:123456789012:key/test',
                             environment='dev', providers=SimpleNamespace(create_aws_kms_keyring=lambda **_: keyring))
        payload = bytearray(b'synthetic queue payload')
        claim = cipher.seal(reference(), policy_version='queue-v1', payload=payload)
        self.assertEqual(payload, bytes(len(payload)))
        self.assertEqual(cipher.open(claim), b'synthetic queue payload')
        self.assertNotIn(b'synthetic queue payload', claim.encrypted_payload)
        self.assertNotIn('psn.job.fixture', repr(claim))
        for bad in (replace(claim, reference=replace(claim.reference, attempt_id=str(uuid4()))),
                    replace(claim, reference=replace(claim.reference, expires_at=1300)),
                    replace(claim, policy_version='other'), replace(claim, encrypted_dek=b'wrong')):
            with self.assertRaisesRegex(ValueError, 'unable to decrypt AI claim'):
                cipher.open(bad)


class ClaimStoreTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        registry = DynamoRegistry('registry', '2026-11', resource=Mock(), client=self.client, auth_table='auth')
        self.store = DynamoClaimStore(client=self.client, table_name='claims', registry=registry)
        self.claim = EncryptedClaim(reference(), 'queue-v1', b'ciphertext', b'wrapped-dek')

    def test_stage_requires_matching_pending_execution_and_account_epoch(self):
        self.store.stage(self.claim, tenant_id='alice', auth_epoch=5, now=1000)
        operations = self.client.transact_write_items.call_args.kwargs['TransactItems']
        auth = operations[0]['ConditionCheck']
        self.assertIn('deletion_lock_request', auth['ConditionExpression'])
        self.assertEqual(auth['ExpressionAttributeValues'][':expected_epoch'], {'N': '5'})
        select = operations[1]['Update']
        self.assertEqual(select['Key']['pk'], {'S': f'EXEC#{self.claim.reference.job_id}'})
        self.assertEqual(select['ExpressionAttributeValues'][':owner'], {'S': 'alice'})
        self.assertEqual(select['ExpressionAttributeValues'][':pending'], {'S': 'PENDING'})
        self.assertIn('claim_reference = :reference AND claim_auth_epoch = :epoch', select['ConditionExpression'])
        put = operations[2]['Put']
        self.assertIn('attribute_not_exists(pk) OR', put['ConditionExpression'])
        self.assertNotIn('alice', str(put))
        self.assertEqual(put['Item']['encrypted_dek'], {'B': b'wrapped-dek'})
        self.client.get_item.return_value = {'Item': put['Item']}
        self.assertEqual(self.store.get(self.claim.reference), self.claim)
        self.assertTrue(self.client.get_item.call_args.kwargs['ConsistentRead'])
        put['Item']['attempt_id'] = {'S': str(uuid4())}
        with self.assertRaises(ClaimConflict):
            self.store.get(self.claim.reference)

    def test_invalid_epoch_expired_reference_and_ownership_conflict_fail_closed(self):
        with self.assertRaises(ClaimConflict):
            self.store.stage(self.claim, tenant_id='alice', auth_epoch=None, now=1000)
        with self.assertRaises(ClaimConflict):
            self.store.stage(self.claim, tenant_id='alice', auth_epoch=5, now=1050)
        self.client.transact_write_items.assert_not_called()
        self.client.transact_write_items.side_effect = ClientError({
            'Error': {'Code': 'TransactionCanceledException'},
            'CancellationReasons': [{'Code': 'ConditionalCheckFailed'}],
        }, 'TransactWriteItems')
        with self.assertRaises(ClaimConflict):
            self.store.stage(self.claim, tenant_id='alice', auth_epoch=5, now=1000)
        self.store.purge(self.claim.reference)
        delete = self.client.delete_item.call_args.kwargs
        self.assertIn('attempt_id = :attempt', delete['ConditionExpression'])
        self.assertIn('expires_at = :expires', delete['ConditionExpression'])
        self.assertEqual(delete['ReturnValuesOnConditionCheckFailure'], 'NONE')


    def test_expiry_records_only_pending_bound_execution_without_charging(self):
        self.store.stage(self.claim, tenant_id='alice', auth_epoch=5, now=1000)
        binding = self.client.transact_write_items.call_args.kwargs['TransactItems'][1]['Update']['ExpressionAttributeValues']
        self.client.get_item.return_value = {'Item': {'tenant_id': {'S': 'alice'}, 'state': {'S': 'RESERVED'},
            'claim_reference': binding[':reference'], 'claim_auth_epoch': binding[':epoch']}}
        self.client.transact_write_items.reset_mock()
        self.assertFalse(self.store.record_expired(self.claim.reference, now=1050))
        self.client.transact_write_items.assert_not_called()
        self.client.get_item.return_value['Item']['state'] = {'S': 'PENDING'}
        self.assertTrue(self.store.record_expired(self.claim.reference, now=1050))
        ops = self.client.transact_write_items.call_args.kwargs['TransactItems']
        account, execution, result = [next(iter(op.values())) for op in ops]
        self.assertEqual(account['ExpressionAttributeValues'][':expected_epoch'], {'N': '5'})
        self.assertIn('#state = :pending AND tenant_id = :owner', execution['ConditionExpression'])
        self.assertEqual(result['Item']['error_code'], {'S': 'EXPIRED_RETRY_REQUIRED'})
        self.assertEqual(result['Item']['actual_cost_usd'], {'N': '0'})

    def test_worker_expiry_creates_only_the_result_with_update_item(self):
        self.store.registry._claim_worker = True
        self.store.stage(self.claim, tenant_id='alice', auth_epoch=5, now=1000)
        binding = self.client.transact_write_items.call_args.kwargs['TransactItems'][1]['Update']['ExpressionAttributeValues']
        self.client.get_item.return_value = {'Item': {'tenant_id': {'S': 'alice'}, 'state': {'S': 'PENDING'},
            'claim_reference': binding[':reference'], 'claim_auth_epoch': binding[':epoch']}}
        self.assertTrue(self.store.record_expired(self.claim.reference, now=1050))
        actions = self.client.transact_write_items.call_args.kwargs['TransactItems']
        self.assertEqual([next(iter(op)) for op in actions], ['ConditionCheck', 'Update', 'Update'])
        creation = actions[-1]['Update']
        self.assertEqual(creation['Key']['sk'], {'S': 'RESULT'})
        self.assertEqual(creation['ConditionExpression'], 'attribute_not_exists(pk)')
        self.assertEqual(creation['ReturnValuesOnConditionCheckFailure'], 'NONE')
        names = creation['ExpressionAttributeNames']
        values = creation['ExpressionAttributeValues']
        fields = {}
        for part in creation['UpdateExpression'].removeprefix('SET ').split(', '):
            alias, placeholder = part.split(' = ')
            fields[names[alias]] = values[placeholder]
        self.assertEqual(fields['error_code'], {'S': 'EXPIRED_RETRY_REQUIRED'})
        self.assertEqual(fields['actual_cost_usd'], {'N': '0'})


    def test_status_can_reconcile_expired_bound_execution_without_a_claim_read(self):
        self.store.stage(self.claim, tenant_id='alice', auth_epoch=5, now=1000)
        actions = self.client.transact_write_items.call_args.kwargs['TransactItems']
        fields = actions[1]['Update']['ExpressionAttributeValues']
        self.client.get_item.return_value = {'Item': {
            'tenant_id': {'S': 'alice'}, 'state': {'S': 'PENDING'},
            'claim_reference': fields[':reference'], 'claim_auth_epoch': fields[':epoch'],
        }}
        self.assertIsNone(self.store.expired_pending_reference(self.claim.reference.job_id, tenant_id='foreign', now=1050))
        self.assertIsNone(self.store.expired_pending_reference(self.claim.reference.job_id, tenant_id='alice', now=1049))
        self.assertEqual(self.store.expired_pending_reference(
            self.claim.reference.job_id, tenant_id='alice', now=1050), self.claim.reference)
        self.assertEqual(self.client.get_item.call_args.kwargs['TableName'], 'registry')
        self.assertEqual(actions[2]['Put']['Item']['expiry_bucket']['S'][:7], 'EXPIRY#')


class ClaimQueueTests(unittest.TestCase):
    def setUp(self):
        self.store, self.sqs, self.cipher, self.clock = Mock(), Mock(), Mock(), Mock(return_value=1000)
        self.queue = ClaimCheckQueue(store=self.store, kms_cipher=self.cipher, sqs=self.sqs,
                                     queue_url='https://queue.example.invalid/claims', clock=self.clock)
        self.claim = EncryptedClaim(reference(), 'queue-v1', b'ciphertext', b'encrypted-dek')
        self.message = {'Body': self.claim.reference.queue_body(), 'ReceiptHandle': 'receipt',
                        'Attributes': {'ApproximateReceiveCount': '1'}}
        self.store.get.return_value = self.claim

    def test_send_only_after_staging_and_receive_requests_delivery_count(self):
        self.queue.enqueue(self.claim, tenant_id='alice', auth_epoch=5)
        self.store.stage.assert_called_once_with(self.claim, tenant_id='alice', auth_epoch=5, now=1000)
        self.sqs.send_message.assert_called_once_with(QueueUrl=self.queue.queue_url,
                                                      MessageBody=self.claim.reference.queue_body())
        self.store.stage.side_effect = ClaimConflict('account locked')
        with self.assertRaises(ClaimConflict):
            self.queue.enqueue(self.claim, tenant_id='alice', auth_epoch=5)
        self.sqs.send_message.assert_called_once()
        self.queue.receive(wait_seconds=2)
        self.assertEqual(self.sqs.receive_message.call_args.kwargs['MessageSystemAttributeNames'], ['ApproximateReceiveCount'])

    def test_success_purges_claim_before_acknowledgement_and_wipes_plaintext(self):
        events = Mock()
        self.store.purge.side_effect = events.purge
        self.sqs.delete_message.side_effect = events.delete
        payload = bytearray(b'synthetic input')
        self.cipher.open.return_value = payload
        execute, expired = Mock(return_value='SETTLED'), Mock()
        self.assertEqual(self.queue.process(self.message, execute=execute, record_expired=expired), 'SETTLED')
        self.assertEqual([call[0] for call in events.mock_calls], ['purge', 'delete'])
        self.assertEqual(payload, bytes(len(payload)))
        expired.assert_not_called()

    def test_expired_or_missing_claim_never_reaches_executor(self):
        execute, expired = Mock(), Mock()
        self.clock.return_value = self.claim.reference.expires_at
        self.assertEqual(self.queue.process(self.message, execute=execute, record_expired=expired), 'EXPIRED_RETRY_REQUIRED')
        self.store.get.assert_not_called()
        self.clock.return_value = 1000
        self.store.get.return_value = None
        self.assertEqual(self.queue.process(self.message, execute=execute, record_expired=expired), 'EXPIRED_RETRY_REQUIRED')
        execute.assert_not_called()
        self.cipher.open.assert_not_called()
        self.assertEqual(expired.call_count, 2)

    def test_expiry_during_decryption_stops_dispatch_and_wipes_the_buffer(self):
        self.clock.side_effect = [1000, self.claim.reference.expires_at]
        payload = bytearray(b'synthetic input')
        self.cipher.open.return_value = payload
        execute, expired = Mock(), Mock()
        self.assertEqual(self.queue.process(self.message, execute=execute, record_expired=expired),
                         'EXPIRED_RETRY_REQUIRED')
        self.assertEqual(payload, bytes(len(payload)))
        execute.assert_not_called()
        expired.assert_called_once_with(self.claim.reference)

    def test_retry_and_delivery_limit_leave_reference_unchanged(self):
        execute, expired = Mock(return_value='RETRY'), Mock()
        self.cipher.open.side_effect = lambda _: bytearray(b'synthetic retry')
        for count in ('1', '2', '3'):
            self.message['Attributes']['ApproximateReceiveCount'] = count
            self.assertEqual(self.queue.process(self.message, execute=execute, record_expired=expired), 'RETRY')
        self.message['Attributes']['ApproximateReceiveCount'] = '4'
        self.assertEqual(self.queue.process(self.message, execute=execute, record_expired=expired), 'RETRY_UNAVAILABLE')
        self.assertEqual(execute.call_count, 3)
        self.assertTrue(all(call.args[0] == self.claim.reference for call in execute.call_args_list))
        self.store.purge.assert_not_called()
        self.sqs.delete_message.assert_not_called()


class ClaimWorkerTests(unittest.TestCase):
    def setUp(self):
        store, cipher, sqs, self.clock = Mock(), Mock(), Mock(), Mock(return_value=1000)
        self.queue = ClaimCheckQueue(store=store, kms_cipher=cipher, sqs=sqs, queue_url='fake', clock=self.clock)
        self.service = SimpleNamespace(registry=store.registry, execute_external=AsyncMock(
            return_value=SimpleNamespace(state='SUCCEEDED')))
        self.worker = ExternalClaimWorker(queue=self.queue, service=self.service)
        self.reference = reference()
        self.message = {'Body': self.reference.queue_body(), 'ReceiptHandle': 'receipt',
                        'Attributes': {'ApproximateReceiveCount': '1'}}
        store.execution_binding.return_value = SimpleNamespace(tenant_id='alice', epoch=5, state='PENDING')
        cipher.open.return_value = bytearray(json.dumps({'tenant_id': 'alice', 'prompt': FIXTURE_PROMPT}).encode())

    def test_worker_uses_bound_owner_epoch_and_expiry(self):
        self.assertEqual(self.worker.process(self.message), 'SETTLED')
        run = self.service.execute_external.await_args
        self.assertEqual(run.args[0].tenant_id, 'alice')
        self.assertEqual(run.args[1], self.reference.job_id)
        self.assertEqual(run.kwargs, {'expected_epoch': 5, 'expires_at': self.reference.expires_at})
        self.queue.store.purge.assert_called_once_with(self.reference)

    def test_duplicate_reserved_claim_skips_plaintext_and_provider(self):
        self.queue.store.execution_binding.return_value.state = 'RESERVED'
        self.assertEqual(self.worker.process(self.message), 'SETTLED')
        self.queue.store.get.assert_not_called()
        self.queue.cipher.open.assert_not_called()
        self.service.execute_external.assert_not_awaited()
        self.queue.store.record_expired.assert_not_called()

    def test_worker_does_not_accept_other_tenant_and_wipes_invalid_payload(self):
        payload = bytearray(json.dumps({'tenant_id': 'other', 'prompt': FIXTURE_PROMPT}).encode())
        self.queue.cipher.open.return_value = payload
        with self.assertRaises(ClaimConflict):
            self.worker.process(self.message)
        self.assertEqual(payload, bytes(len(payload)))
        self.service.execute_external.assert_not_awaited()
        self.queue.sqs.delete_message.assert_not_called()
