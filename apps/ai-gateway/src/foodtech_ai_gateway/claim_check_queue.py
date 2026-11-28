"""DynamoDB persistence and SQS metadata transport for encrypted AI claims."""

from dataclasses import asdict, dataclass, field
from decimal import Decimal

from boto3.dynamodb.types import Binary, TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError

from .claim_check import ClaimReference, EncryptedClaim, MAX_RETENTION_SECONDS, expiry_bucket


class ClaimConflict(Exception):
    pass


@dataclass(frozen=True)
class ClaimExecution:
    tenant_id: str = field(repr=False)
    epoch: int
    state: str


class DynamoClaimStore:
    def __init__(self, *, client, table_name, registry):
        if not table_name or table_name in {registry.auth_table, registry.table_name}:
            raise ValueError('dedicated AI claim table required')
        self.client, self.table_name, self.registry = client, table_name, registry
        self.serializer, self.deserializer = TypeSerializer(), TypeDeserializer()

    def _encode(self, data):
        return {name: self.serializer.serialize(value) for name, value in data.items()}

    @staticmethod
    def _key(reference):
        return {'pk': f'CLAIM#{reference.job_id}', 'sk': 'META'}

    def _item(self, claim):
        reference = claim.reference
        return {**self._key(reference), **asdict(reference), 'schema': '1', 'policy_version': claim.policy_version,
                'encrypted_payload': claim.encrypted_payload, 'encrypted_dek': claim.encrypted_dek,
                'expiry_bucket': expiry_bucket(reference.job_id)}

    def initial_write(self, claim):
        return {'Put': {'TableName': self.table_name, 'Item': self._encode(self._item(claim)),
                        'ConditionExpression': 'attribute_not_exists(pk)',
                        'ReturnValuesOnConditionCheckFailure': 'NONE'}}

    def stage(self, claim, *, tenant_id, auth_epoch, now):
        reference = claim.reference
        if type(auth_epoch) is not int or not 0 <= auth_epoch < 2**63:
            raise ClaimConflict('authenticated epoch required to stage AI claim')
        if type(now) is not int or not now < reference.expires_at <= now + MAX_RETENTION_SECONDS:
            raise ClaimConflict('AI claim retention window expired or invalid')
        item = self._item(claim)
        attributes = self._encode(item)
        # A retry can publish only the exact sealed record, under the same live account gate.
        names = {f'#a{index}': name for index, name in enumerate(item)}
        equal = {f':a{index}': value for index, value in enumerate(item.values())}
        condition = ' AND '.join(f'#a{index} = :a{index}' for index in range(len(item)))
        try:
            self.client.transact_write_items(TransactItems=[
                self.registry._active_tenant_guard(tenant_id, expected_epoch=auth_epoch),
                {'Update': {'TableName': self.registry.table_name,
                    'Key': self._encode({'pk': f'EXEC#{reference.job_id}', 'sk': 'META'}),
                    'ConditionExpression': '#state = :pending AND tenant_id = :owner '
                        'AND (attribute_not_exists(claim_reference) OR '
                        '(claim_reference = :reference AND claim_auth_epoch = :epoch))',
                    'UpdateExpression': 'SET claim_reference = :reference, claim_auth_epoch = :epoch, #version = #version + :one',
                    'ExpressionAttributeNames': {'#state': 'state', '#version': 'version'},
                    'ExpressionAttributeValues': self._encode({':pending': 'PENDING', ':owner': tenant_id,
                        ':reference': asdict(reference), ':epoch': auth_epoch, ':one': 1}),
                    'ReturnValuesOnConditionCheckFailure': 'NONE'}},
                {'Put': {'TableName': self.table_name, 'Item': attributes,
                         'ConditionExpression': f'attribute_not_exists(pk) OR ({condition})',
                         'ExpressionAttributeNames': names, 'ExpressionAttributeValues': self._encode(equal),
                         'ReturnValuesOnConditionCheckFailure': 'NONE'}},
            ])
        except ClientError as error:
            if error.response.get('Error', {}).get('Code') == 'TransactionCanceledException' and any(
                    reason.get('Code') == 'ConditionalCheckFailed'
                    for reason in (error.response.get('CancellationReasons') or [])):
                raise ClaimConflict('AI claim or account state changed') from None
            raise

    def _execution_item(self, job_id):
        return self.client.get_item(TableName=self.registry.table_name,
            Key=self._encode({'pk': f'EXEC#{job_id}', 'sk': 'META'}), ConsistentRead=True,
            ProjectionExpression='tenant_id, claim_reference, claim_auth_epoch, #state',
            ExpressionAttributeNames={'#state': 'state'}).get('Item')

    def confirmed_reference(self, job_id, *, tenant_id, auth_epoch):
        item = self._execution_item(job_id)
        if (not item or item.get('tenant_id') != {'S': tenant_id}
                or item.get('claim_auth_epoch') != {'N': str(auth_epoch)}):
            return None
        return self._stored_reference(item, job_id)

    def expired_pending_reference(self, job_id, *, tenant_id, now):
        item = self._execution_item(job_id)
        if (not item or item.get('tenant_id') != {'S': tenant_id}
                or item.get('state') != {'S': 'PENDING'} or 'claim_reference' not in item):
            return None
        reference = self._stored_reference(item, job_id)
        return reference if reference.expires_at <= now else None

    def _stored_reference(self, item, job_id):
        try:
            data = self.deserializer.deserialize(item['claim_reference'])
            expiry = data['expires_at']
            if not isinstance(expiry, Decimal) or not expiry.is_finite() or expiry != int(expiry):
                raise ValueError
            reference = ClaimReference(**{**data, 'expires_at': int(expiry)})
            if reference.job_id != job_id:
                raise ValueError
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ClaimConflict('invalid AI claim confirmation binding') from None
        return reference

    def execution_binding(self, reference):
        item = self._execution_item(reference.job_id)
        if not item or item.get('claim_reference') != self._encode({'ref': asdict(reference)})['ref']:
            return None
        try:
            row = {name: self.deserializer.deserialize(value) for name, value in item.items()}
            epoch, tenant, state = row['claim_auth_epoch'], row['tenant_id'], row['state']
            if (not isinstance(epoch, Decimal) or not epoch.is_finite() or not 0 <= epoch < 2**63
                    or epoch != int(epoch) or not isinstance(tenant, str) or not tenant or len(tenant) > 128
                    or state not in {'PENDING', 'RESERVED', 'SUCCEEDED', 'FAILED'}):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise ClaimConflict('invalid AI claim execution binding') from None
        return ClaimExecution(tenant, int(epoch), state)

    def verify_publish(self, reference, *, tenant_id, auth_epoch):
        try:
            self.client.transact_write_items(TransactItems=[
                self.registry._active_tenant_guard(tenant_id, expected_epoch=auth_epoch),
                {'ConditionCheck': {'TableName': self.registry.table_name,
                    'Key': self._encode({'pk': f'EXEC#{reference.job_id}', 'sk': 'META'}),
                    'ConditionExpression': '#state = :pending AND tenant_id = :owner '
                        'AND claim_reference = :reference AND claim_auth_epoch = :epoch',
                    'ExpressionAttributeNames': {'#state': 'state'},
                    'ExpressionAttributeValues': self._encode({':pending': 'PENDING', ':owner': tenant_id,
                        ':reference': asdict(reference), ':epoch': auth_epoch}),
                    'ReturnValuesOnConditionCheckFailure': 'NONE'}},
            ])
        except self.client.exceptions.TransactionCanceledException as error:
            raise ClaimConflict('AI claim publish authorization changed') from error

    def record_expired(self, reference, *, now):
        binding = self.execution_binding(reference)
        if binding is None or binding.state != 'PENDING':
            return False
        pk = f'EXEC#{reference.job_id}'
        try:
            self.client.transact_write_items(TransactItems=[
                self.registry._active_tenant_guard(binding.tenant_id, expected_epoch=binding.epoch),
                {'Update': {'TableName': self.registry.table_name, 'Key': self._encode({'pk': pk, 'sk': 'META'}),
                    'ConditionExpression': '#state = :pending AND tenant_id = :owner '
                                           'AND claim_reference = :reference AND claim_auth_epoch = :epoch',
                    'UpdateExpression': 'SET #state = :failed, #version = #version + :one',
                    'ExpressionAttributeNames': {'#state': 'state', '#version': 'version'},
                    'ExpressionAttributeValues': self._encode({':pending': 'PENDING', ':owner': binding.tenant_id,
                        ':reference': asdict(reference), ':epoch': binding.epoch, ':failed': 'FAILED', ':one': 1}),
                    'ReturnValuesOnConditionCheckFailure': 'NONE'}},
                {'Put': {'TableName': self.registry.table_name, 'ConditionExpression': 'attribute_not_exists(pk)',
                         'Item': self._encode({'pk': pk, 'sk': 'RESULT', 'state': 'FAILED',
                             'error_code': 'EXPIRED_RETRY_REQUIRED', 'actual_cost_usd': 0,
                             'expires': now + 90 * 86400}),
                         'ReturnValuesOnConditionCheckFailure': 'NONE'}},
            ])
        except ClientError as error:
            if not (error.response.get('Error', {}).get('Code') == 'TransactionCanceledException'
                    and any(reason.get('Code') == 'ConditionalCheckFailed'
                            for reason in (error.response.get('CancellationReasons') or []))):
                raise
            current = self.execution_binding(reference)
            if current is not None and current.state == 'PENDING':
                raise ClaimConflict('AI claim expiry could not be recorded') from None
            return False
        return True

    def get(self, reference):
        item = self.client.get_item(TableName=self.table_name, Key=self._encode(self._key(reference)),
                                    ConsistentRead=True).get('Item')
        if item is None:
            return None
        try:
            expected = self._encode({**self._key(reference), **asdict(reference), 'schema': '1'})
            if not isinstance(item, dict) or any(item.get(name) != value for name, value in expected.items()):
                raise ValueError
            row = {name: self.deserializer.deserialize(value) for name, value in item.items()}
            payload, dek = row['encrypted_payload'], row['encrypted_dek']
            return EncryptedClaim(reference, row['policy_version'],
                                  bytes(payload) if isinstance(payload, Binary) else payload,
                                  bytes(dek) if isinstance(dek, Binary) else dek)
        except (KeyError, TypeError, ValueError):
            raise ClaimConflict('AI claim does not match reference') from None

    def purge(self, reference):
        purge_claim(self.client, self.table_name, reference)


def purge_claim(client, table_name, reference, *, expires_before=None):
    serializer = TypeSerializer()
    values = {':attempt': reference.attempt_id, ':tenant': reference.tenant_pseudonym,
              ':expires': reference.expires_at}
    condition = 'attempt_id = :attempt AND tenant_pseudonym = :tenant AND expires_at = :expires'
    if expires_before is not None:
        values[':cutoff'] = expires_before
        condition += ' AND expires_at <= :cutoff'
    try:
        client.delete_item(TableName=table_name,
            Key={'pk': {'S': f'CLAIM#{reference.job_id}'}, 'sk': {'S': 'META'}},
            ConditionExpression=f'attribute_not_exists(pk) OR ({condition})',
            ExpressionAttributeValues={name: serializer.serialize(value) for name, value in values.items()},
            ReturnValues='NONE', ReturnValuesOnConditionCheckFailure='NONE')
    except ClientError as error:
        if error.response.get('Error', {}).get('Code') == 'ConditionalCheckFailedException':
            raise ClaimConflict('AI claim changed before deletion') from None
        raise


class ClaimCheckQueue:
    def __init__(self, *, store, kms_cipher, sqs, queue_url, clock):
        if not queue_url:
            raise ValueError('AI claim queue required')
        self.store, self.cipher = store, kms_cipher
        self.sqs, self.queue_url, self.clock = sqs, queue_url, clock

    def enqueue(self, claim, *, tenant_id, auth_epoch):
        self.store.stage(claim, tenant_id=tenant_id, auth_epoch=auth_epoch, now=int(self.clock()))
        self.publish_existing(claim.reference)

    def publish_existing(self, reference):
        self.sqs.send_message(QueueUrl=self.queue_url, MessageBody=reference.queue_body())

    def receive(self, *, wait_seconds=20):
        if type(wait_seconds) is not int or not 0 <= wait_seconds <= 20:
            raise ValueError('invalid AI claim receive wait')
        return self.sqs.receive_message(QueueUrl=self.queue_url, MaxNumberOfMessages=1,
            WaitTimeSeconds=wait_seconds, MessageSystemAttributeNames=['ApproximateReceiveCount']).get('Messages', [])

    def process(self, message, *, execute, record_expired, already_started=None):
        if not isinstance(message, dict):
            raise ValueError('invalid SQS AI claim message')
        reference = ClaimReference.from_queue_body(message.get('Body'))
        receipt = message.get('ReceiptHandle')
        attributes = message.get('Attributes')
        count = attributes.get('ApproximateReceiveCount') if isinstance(attributes, dict) else None
        if not isinstance(receipt, str) or not receipt or not isinstance(count, str) or count not in {'1', '2', '3'}:
            return 'RETRY_UNAVAILABLE'
        if already_started is not None and already_started(reference):
            self.store.purge(reference)
            self._acknowledge(receipt)
            return 'SETTLED'
        if self.clock() >= reference.expires_at:
            return self._expire(reference, receipt, record_expired)
        claim = self.store.get(reference)
        if claim is None:
            return self._expire(reference, receipt, record_expired)
        payload = self.cipher.open(claim)
        try:
            if self.clock() >= reference.expires_at:
                return self._expire(reference, receipt, record_expired)
            # The Gateway callback checks live authorization and persists a terminal outcome.
            outcome = execute(reference, payload)
        finally:
            payload[:] = b'\x00' * len(payload)
        if outcome == 'RETRY':
            return outcome
        if outcome != 'SETTLED':
            raise ValueError('invalid AI claim execution outcome')
        self.store.purge(reference)
        self._acknowledge(receipt)
        return outcome

    def _expire(self, reference, receipt, record_expired):
        # The status callback must preserve prior terminal outcomes for duplicate receipts.
        self.store.purge(reference)
        record_expired(reference)
        self._acknowledge(receipt)
        return 'EXPIRED_RETRY_REQUIRED'

    def _acknowledge(self, receipt):
        self.sqs.delete_message(QueueUrl=self.queue_url, ReceiptHandle=receipt)
