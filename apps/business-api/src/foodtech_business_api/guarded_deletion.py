"""Prepare one atomic deletion lock across separate security domains.

This is an internal primitive. It does not authenticate callers, resolve Vault
records, issue scoped roles, erase data or expose a public deletion API.
"""
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from uuid import UUID

from .subject_identity import valid_subject

import boto3
from boto3.dynamodb.types import TypeSerializer

from .capsule_writer import CapsuleWriter
from .account_withdrawal import (DISPATCH_STATE, GRACE_SECONDS, LEGACY_WITHDRAWAL_TRIAL_MARKER,
                                 SYNTHETIC_EXPIRY_MARKER)


def create_absent_item_update(table_name, item):
    """Create one keyed item with an attribute-scoped, conditional Update."""
    key = {field: item[field] for field in ("pk", "sk")}
    fields = [field for field in item if field not in key]
    names = {f"#field{i}": name for i, name in enumerate(fields)}
    values = {f":field{i}": item[name] for i, name in enumerate(fields)}
    assignments = [f"#field{i} = :field{i}" for i in range(len(fields))]
    return {"Update": {"TableName": table_name, "Key": key,
                       "UpdateExpression": "SET " + ", ".join(assignments),
                       "ConditionExpression": "attribute_not_exists(pk) AND attribute_not_exists(sk)",
                       "ExpressionAttributeNames": names, "ExpressionAttributeValues": values,
                       "ReturnValuesOnConditionCheckFailure": "NONE"}}


@dataclass(frozen=True)
class VaultSnapshot:
    """Trusted server-side resolution; never populate from a request body."""
    authenticated_subject: str = field(repr=False)
    vault_id: str = field(repr=False)
    vault_revision: int
    capsule_locator: str = field(repr=False)
    capsule_revision: int
    auth_epoch: int
    withdrawal_request_id: str | None = field(default=None, repr=False)
    withdrawal_requested_at: int | None = field(default=None, repr=False)
    withdrawal_deadline: int | None = field(default=None, repr=False)


class GuardedDeletion:
    def __init__(self, *, auth_table: str, registry_table: str, vault_table: str,
                 capsule_table: str, approved_purposes: frozenset[str], client=None):
        tables = (auth_table, registry_table, vault_table, capsule_table)
        if any(not isinstance(table, str) or not table for table in tables) or len(set(tables)) != 4:
            raise ValueError("separate security-domain tables are required")
        self.auth_table, self.registry_table, self.vault_table = auth_table, registry_table, vault_table
        self.capsule_table = capsule_table
        self.client = client or boto3.client("dynamodb", region_name="ap-southeast-2")
        self.writer = CapsuleWriter(capsule_table, approved_purposes, client=self.client)
        self.serializer = TypeSerializer()

    def _item(self, values: dict) -> dict:
        return {name: self.serializer.serialize(value) for name, value in values.items()}

    def recover_locked_request(self, *, subject: str, request_id: str, vault_id: str, internal_user_id: str,
                               capsule_locator: str) -> dict:
        """Confirm a known locked request from one consistent four-table snapshot.

        The caller must authenticate the owner and resolve identifiers through
        the trusted recovery boundary. No ciphertext or locator is returned. This
        checks the lock only; it does not prove deletion or backup reconciliation.
        """
        try:
            if not valid_subject(subject) or str(UUID(request_id)) != request_id or str(UUID(vault_id)) != vault_id or \
                    str(UUID(internal_user_id)) != internal_user_id or \
                    not isinstance(capsule_locator, str) or not re.fullmatch(r'[A-Za-z0-9_-]{43}', capsule_locator):
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            raise ValueError('invalid guarded recovery scope') from None
        get = lambda table, key: {'Get': {'TableName': table, 'Key': self._item(key)}}
        result = self.client.transact_get_items(TransactItems=[
            get(self.auth_table, {'pk': f'USER#{subject}'}),
            get(self.vault_table, {'pk': vault_id, 'sk': 'META'}),
            get(self.capsule_table, {'pk': capsule_locator, 'sk': 'META'}),
            get(self.registry_table, {'pk': 'REGISTRY', 'sk': f'REQ#{request_id}'}),
        ])
        try:
            records = result['Responses']
            if not isinstance(records, list) or len(records) != 4:
                raise ValueError
            auth, vault, capsule, registry = (record.get('Item') for record in records)
            if not all(isinstance(item, dict) for item in (auth, vault, capsule, registry)) or \
                    auth.get('pk') != {'S': f'USER#{subject}'} or auth.get('vault_id') != {'S': vault_id} or \
                    auth.get('suspended') != {'BOOL': True} or auth.get('deletion_lock_request') != {'S': request_id} or \
                    vault.get('pk') != {'S': vault_id} or vault.get('sk') != {'S': 'META'} or \
                    vault.get('capsule_locator') != {'S': capsule_locator} or \
                    vault.get('internal_user_id') != {'S': internal_user_id} or \
                    capsule.get('pk') != {'S': capsule_locator} or capsule.get('sk') != {'S': 'META'} or \
                    any(item.get('state') != {'S': 'DELETION_LOCKED'} or
                        item.get('deletion_request_id') != {'S': request_id} for item in (vault, capsule)) or \
                    registry.get('pk') != {'S': 'REGISTRY'} or registry.get('sk') != {'S': f'REQ#{request_id}'} or \
                    registry.get('request_id') != {'S': request_id} or registry.get('status') != {'S': 'DELETING'} or \
                    any(not isinstance(registry.get(field, {}).get('B'), bytes) or not registry[field]['B']
                        for field in ('encrypted_user_id', 'encrypted_capsule_locator')):
                raise ValueError
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ValueError('guarded deletion recovery unavailable') from None
        return {'status': 'DELETING'}

    def lock_and_register(self, *, subject: str, request_id: str, snapshot: VaultSnapshot,
                          encrypted_user_id: bytes, encrypted_capsule_locator: bytes,
                          requested_at: str, policy_version: str, attempt_id: str | None = None,
                          synthetic_expiry: bool = False, indexed_only: bool = False) -> None:
        """Atomically lock auth, Vault and Capsule and register encrypted tombstone.

        Ciphertexts must be made from the same trusted snapshot and request. All
        Vault and Capsule writers must honor their locks and advance revisions.
        Repeat identical prepared inputs with the same attempt token. A newly
        prepared encryption uses a new attempt ID; conditional domain locks and
        the unique registry request still prevent a second commit for that job.
        """
        try:
            if not isinstance(snapshot, VaultSnapshot) or snapshot.authenticated_subject != subject or \
                    not valid_subject(subject) or str(UUID(request_id)) != request_id or \
                    str(UUID(snapshot.vault_id)) != snapshot.vault_id:
                raise ValueError
            if attempt_id is not None and str(UUID(attempt_id)) != attempt_id:
                raise ValueError
            if type(snapshot.vault_revision) is not int or not 1 <= snapshot.vault_revision < 2**63 - 1:
                raise ValueError
            if type(snapshot.auth_epoch) is not int or not 0 <= snapshot.auth_epoch < 2**63 - 1:
                raise ValueError
            when = datetime.fromisoformat(requested_at.replace("Z", "+00:00"))
            if when.tzinfo is None or when.utcoffset() != timezone.utc.utcoffset(when):
                raise ValueError
            if not isinstance(policy_version, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", policy_version):
                raise ValueError
            if any(not isinstance(value, bytes) or not 1 <= len(value) <= 65536
                   for value in (encrypted_user_id, encrypted_capsule_locator)):
                raise ValueError
            capsule_action = self.writer.lock_action(locator=snapshot.capsule_locator, request_id=request_id,
                                                     expected_revision=snapshot.capsule_revision)
        except (ValueError, TypeError, AttributeError):
            raise ValueError("invalid guarded deletion request") from None
        auth_names = {'#epoch': 'epoch'}
        auth_values = {':yes': True, ':request': request_id, ':one': 1,
                       ':vault': snapshot.vault_id, ':expected_epoch': snapshot.auth_epoch}
        if snapshot.withdrawal_request_id is None:
            if snapshot.withdrawal_requested_at is not None or snapshot.withdrawal_deadline is not None:
                raise ValueError('invalid withdrawal deletion snapshot')
            eligibility = 'attribute_not_exists(#withdrawal) AND (attribute_not_exists(suspended) OR suspended = :no)'
            auth_values[':no'] = False
        else:
            if snapshot.withdrawal_request_id != request_id or \
                    type(snapshot.withdrawal_requested_at) is not int or snapshot.withdrawal_requested_at <= 0 or \
                    type(snapshot.withdrawal_deadline) is not int or \
                    snapshot.withdrawal_deadline - snapshot.withdrawal_requested_at != GRACE_SECONDS or \
                    snapshot.withdrawal_deadline > int(time.time()) or \
                    when.timestamp() != snapshot.withdrawal_requested_at:
                raise ValueError('withdrawal is not due for deletion')
            eligibility = 'suspended = :yes AND #withdrawal = :deleting AND withdrawal_request_id = :request AND ' \
                          'withdrawal_requested_at = :withdrawal_at AND withdrawal_deadline = :deadline'
            auth_values.update({':deleting': 'DELETING', ':withdrawal_at': snapshot.withdrawal_requested_at,
                                ':deadline': snapshot.withdrawal_deadline})
        auth_update = 'SET suspended = :yes, deletion_lock_request = :request ADD #epoch :one'
        if indexed_only and (synthetic_expiry or snapshot.withdrawal_request_id is None):
            raise ValueError('indexed deletion requires a regular expired withdrawal')
        if snapshot.withdrawal_request_id is not None:
            auth_names['#trial'] = SYNTHETIC_EXPIRY_MARKER
            if synthetic_expiry:
                eligibility += ' AND #trial = :request'
            else:
                eligibility += ' AND attribute_not_exists(#trial)'
                auth_names['#dispatch'] = DISPATCH_STATE
                auth_update += ' REMOVE #dispatch'
                if indexed_only:
                    auth_names['#legacy_trial'] = LEGACY_WITHDRAWAL_TRIAL_MARKER
                    eligibility += ' AND #dispatch = :deleting AND attribute_not_exists(#legacy_trial)'
        elif synthetic_expiry:
            raise ValueError('synthetic withdrawal must be an expired request')
        auth_names['#withdrawal'] = 'withdrawal_status'
        # The trial role can write only its dedicated request partition.
        registry_partition = f"SYNTHETIC_WITHDRAWAL#{request_id}" if synthetic_expiry else "REGISTRY"
        tombstone = {"pk": registry_partition, "sk": f"REQ#{request_id}", "request_id": request_id,
                     "requested_at": requested_at, "completed_at": None, "status": "DELETING",
                     "encrypted_user_id": encrypted_user_id, "encrypted_capsule_locator": encrypted_capsule_locator,
                     "reconcile_until": None, "expires_at": None, "ttl_delete_after": None,
                     "policy_version": policy_version, "version": 1}
        if indexed_only:
            for field in ("completed_at", "reconcile_until", "expires_at", "ttl_delete_after"):
                del tombstone[field]
            registry_action = create_absent_item_update(self.registry_table, self._item(tombstone))
        else:
            registry_action = {"Put": {"TableName": self.registry_table, "Item": self._item(tombstone),
                                       "ConditionExpression": "attribute_not_exists(pk) AND attribute_not_exists(sk)"}}
        actions = [
            {"Update": {"TableName": self.auth_table, "Key": self._item({"pk": f"USER#{subject}"}),
                        "UpdateExpression": auth_update,
                        "ConditionExpression": "attribute_not_exists(deletion_lock_request) AND vault_id = :vault "
                                               "AND #epoch = :expected_epoch AND (" + eligibility + ")",
                        "ExpressionAttributeNames": auth_names,
                        "ExpressionAttributeValues": self._item(auth_values)}},
            {"Update": {"TableName": self.vault_table, "Key": self._item({"pk": snapshot.vault_id, "sk": "META"}),
                        "UpdateExpression": "SET #state = :locked, #revision = :next, deletion_request_id = :request",
                        "ConditionExpression": "#state = :active AND #revision = :expected AND capsule_locator = :locator "
                                               "AND attribute_not_exists(deletion_request_id)",
                        "ExpressionAttributeNames": {"#state": "state", "#revision": "revision"},
                        "ExpressionAttributeValues": self._item({":active": "ACTIVE", ":locked": "DELETION_LOCKED",
                            ":expected": snapshot.vault_revision, ":next": snapshot.vault_revision + 1,
                            ":locator": snapshot.capsule_locator, ":request": request_id})}},
            capsule_action,
            registry_action,
        ]
        if indexed_only:
            for action in actions:
                action["Update"]["ReturnValuesOnConditionCheckFailure"] = "NONE"
        self.client.transact_write_items(ClientRequestToken=attempt_id or request_id, TransactItems=actions)
