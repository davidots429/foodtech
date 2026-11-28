"""DynamoDB persistence and SQS metadata transport for encrypted AI claims."""

from dataclasses import asdict

from boto3.dynamodb.types import Binary, TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError

from .claim_check import ClaimReference, EncryptedClaim, MAX_RETENTION_SECONDS


class ClaimConflict(Exception):
    pass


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

    def stage(self, claim, *, tenant_id, auth_epoch, now):
        reference = claim.reference
        if type(auth_epoch) is not int or not 0 <= auth_epoch < 2**63:
            raise ClaimConflict('authenticated epoch required to stage AI claim')
        if type(now) is not int or not now < reference.expires_at <= now + MAX_RETENTION_SECONDS:
            raise ClaimConflict('AI claim retention window expired or invalid')
        item = {**self._key(reference), **asdict(reference), 'schema': '1', 'policy_version': claim.policy_version,
                'encrypted_payload': claim.encrypted_payload, 'encrypted_dek': claim.encrypted_dek}
        attributes = self._encode(item)
        # A retry can publish only the exact sealed record, under the same live account gate.
        names = {f'#a{index}': name for index, name in enumerate(item)}
        equal = {f':a{index}': value for index, value in enumerate(item.values())}
        condition = ' AND '.join(f'#a{index} = :a{index}' for index in range(len(item)))
        try:
            self.client.transact_write_items(TransactItems=[
                self.registry._active_tenant_guard(tenant_id, expected_epoch=auth_epoch),
                {'ConditionCheck': {'TableName': self.registry.table_name,
                    'Key': self._encode({'pk': f'EXEC#{reference.job_id}', 'sk': 'META'}),
                    'ConditionExpression': '#state = :pending AND tenant_id = :owner',
                    'ExpressionAttributeNames': {'#state': 'state'},
                    'ExpressionAttributeValues': self._encode({':pending': 'PENDING', ':owner': tenant_id}),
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
        try:
            self.client.delete_item(TableName=self.table_name, Key=self._encode(self._key(reference)),
                ConditionExpression='attribute_not_exists(pk) OR (attempt_id = :attempt AND tenant_pseudonym = :tenant '
                                    'AND expires_at = :expires)',
                ExpressionAttributeValues=self._encode({':attempt': reference.attempt_id,
                    ':tenant': reference.tenant_pseudonym, ':expires': reference.expires_at}),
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
        self.sqs.send_message(QueueUrl=self.queue_url, MessageBody=claim.reference.queue_body())

    def receive(self, *, wait_seconds=20):
        if type(wait_seconds) is not int or not 0 <= wait_seconds <= 20:
            raise ValueError('invalid AI claim receive wait')
        return self.sqs.receive_message(QueueUrl=self.queue_url, MaxNumberOfMessages=1,
            WaitTimeSeconds=wait_seconds, MessageSystemAttributeNames=['ApproximateReceiveCount']).get('Messages', [])

    def process(self, message, *, execute, record_expired):
        if not isinstance(message, dict):
            raise ValueError('invalid SQS AI claim message')
        reference = ClaimReference.from_queue_body(message.get('Body'))
        receipt = message.get('ReceiptHandle')
        attributes = message.get('Attributes')
        count = attributes.get('ApproximateReceiveCount') if isinstance(attributes, dict) else None
        if not isinstance(receipt, str) or not receipt or not isinstance(count, str) or count not in {'1', '2', '3'}:
            return 'RETRY_UNAVAILABLE'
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
