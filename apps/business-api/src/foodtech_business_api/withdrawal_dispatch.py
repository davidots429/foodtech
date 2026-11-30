"""Internal bounded discovery and expiry-to-lock dispatch, without erasure.

Use a separately authorized worker identity, never a customer or web API role.
Successful locking does not prove writer quiescence or deletion completion.
Discovery can be restarted because account transitions and locks are conditional.
"""
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from uuid import uuid4

from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import BotoCoreError, ClientError

from .account_withdrawal import (DISPATCH_STATE, DynamoWithdrawalStore, LEGACY_WITHDRAWAL_TRIAL_MARKER,
                                 SYNTHETIC_EXPIRY_MARKER, WithdrawalConflict, _integer, _identity,
                                 indexed_withdrawal, withdrawal_read_projection)
from .identity_vault import IdentityVaultConflict


@dataclass(frozen=True)
class WithdrawalScanCursor:
    # Auth scan continuation keys can refer to a session item. Keep them in
    # trusted memory only; never log, serialize, return through HTTP, or persist.
    table_name: str = field(repr=False)
    key: dict = field(repr=False)


DUE_INDEX = "WithdrawalDue"
DUE_STATES = ("PENDING", "DELETING")
_INDEXED_DISPATCH_FIELDS = (
    "pk", "epoch", "withdrawal_status", "withdrawal_request_id", "withdrawal_deadline",
    "deletion_lock_request", DISPATCH_STATE, SYNTHETIC_EXPIRY_MARKER, LEGACY_WITHDRAWAL_TRIAL_MARKER,
)


@dataclass(frozen=True)
class WithdrawalDueCursor:
    # The query continuation contains an authentication subject. Keep it in memory.
    table_name: str = field(repr=False)
    state: str = field(repr=False)
    cutoff: int = field(repr=False)
    key: dict = field(repr=False)


@dataclass(frozen=True)
class WithdrawalDueCandidate:
    subject: str = field(repr=False)
    request_id: str = field(repr=False)


def _due_continuation(key, state, cutoff):
    try:
        if not isinstance(key, dict) or set(key) != {'pk', DISPATCH_STATE, 'withdrawal_deadline'}:
            raise ValueError
        pk = key['pk']
        if key[DISPATCH_STATE] != state or not isinstance(pk, str) or not 1 <= len(pk) <= 2048 or \
                _integer(key['withdrawal_deadline'], 1) > cutoff:
            raise ValueError
        return dict(key)
    except (ValueError, WithdrawalConflict):
        raise ValueError('invalid withdrawal due continuation') from None


class WithdrawalDispatcher:
    def __init__(self, *, auth_table, identity, cipher, deletion, clock=time.time):
        if auth_table.name != identity.auth_table or identity.auth_table != deletion.auth_table or \
                identity.vault_table != deletion.vault_table or identity.capsule_table != deletion.capsule_table:
            raise ValueError('withdrawal dispatch security domains do not match')
        self.auth_table, self.identity, self.cipher, self.deletion = auth_table, identity, cipher, deletion
        self.withdrawal = DynamoWithdrawalStore(table=auth_table)
        self.clock = clock

    def step(self, *, subject, request_id, synthetic_target=None, indexed_only=False):
        if indexed_only and synthetic_target is not None:
            raise ValueError('indexed and synthetic withdrawal scopes cannot be combined')
        now = int(self.clock())
        _identity(subject, request_id, now)
        projection = withdrawal_read_projection(_INDEXED_DISPATCH_FIELDS) if indexed_only else {}
        record = self.auth_table.get_item(Key={'pk': f'USER#{subject}'}, ConsistentRead=True, **projection).get('Item')
        if not isinstance(record, dict) or record.get('withdrawal_request_id') != request_id or \
                not isinstance(record.get('withdrawal_status'), str) or \
                record['withdrawal_status'] not in {'PENDING', 'DELETING'}:
            return {'state': 'STALE'}
        if (synthetic_target is None and SYNTHETIC_EXPIRY_MARKER in record) or (
                indexed_only and LEGACY_WITHDRAWAL_TRIAL_MARKER in record):
            return {'state': 'STALE'}
        if synthetic_target is not None:
            vault_id, capsule_locator = synthetic_target
            if record.get(SYNTHETIC_EXPIRY_MARKER) != request_id or record.get('vault_id') != vault_id:
                return {'state': 'STALE'}
        if 'deletion_lock_request' in record:
            # A previous response might have been lost. An independent guarded
            # recovery boundary must verify all locks and ciphertext ownership.
            return {'state': 'RECOVERY_REQUIRED'}
        if indexed_only and not indexed_withdrawal(record):
            return {'state': 'STALE'}
        if _integer(record.get('withdrawal_deadline'), 1) > now:
            return {'state': 'NOT_DUE'}
        if synthetic_target is not None:
            vault = self.identity.client.get_item(
                TableName=self.identity.vault_table, Key={'pk': {'S': vault_id}, 'sk': {'S': 'META'}},
                ConsistentRead=True, ProjectionExpression='capsule_locator',
            ).get('Item')
            if not vault or vault.get('capsule_locator') != {'S': capsule_locator}:
                return {'state': 'STALE'}
        expiry_scope = {'synthetic_vault_id': vault_id} if synthetic_target is not None else {}
        if indexed_only:
            expiry_scope['indexed_only'] = True
        expired = self.withdrawal.transition(subject=subject, request_id=request_id, now=now,
            action='expire', expected_epoch=_integer(record.get('epoch')), **expiry_scope)
        indexed_scope = {'indexed_only': True} if indexed_only else {}
        snapshot, internal_id = self.identity.resolve_deletion(authenticated_subject=subject,
            expected_epoch=_integer(expired['epoch']), withdrawal_request_id=request_id, **indexed_scope)
        if synthetic_target is not None and (snapshot.vault_id, snapshot.capsule_locator) != synthetic_target:
            internal_id[:] = b'\x00' * len(internal_id)
            raise IdentityVaultConflict('synthetic identity linkage changed')
        lock_scope = {'synthetic_expiry': True} if synthetic_target is not None else {}
        if indexed_only:
            lock_scope['indexed_only'] = True
        locator = bytearray(snapshot.capsule_locator.encode('ascii'))
        try:
            encrypted = self.cipher.seal(request_id, internal_id, locator)
            self.deletion.lock_and_register(subject=subject, request_id=request_id, snapshot=snapshot,
                encrypted_user_id=encrypted['internal_user_id'], encrypted_capsule_locator=encrypted['capsule_locator'],
                requested_at=datetime.fromtimestamp(snapshot.withdrawal_requested_at, timezone.utc).isoformat(),
                policy_version='withdrawal-7d-v1', attempt_id=str(uuid4()), **lock_scope)
        finally:
            for buffer in (internal_id, locator):
                buffer[:] = b'\x00' * len(buffer)
        return {'state': 'LOCKED'}

    def discover_due_page(self, *, state, limit=20, cursor=None):
        """Read one eventually consistent candidate page for one withdrawal state.

        The caller must use step() to revalidate each candidate before mutation.
        Continuations pin the original deadline cutoff and are internal only.
        """
        if state not in DUE_STATES or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('invalid withdrawal due query')
        cutoff = _integer(int(self.clock()), 1)
        args = {'IndexName': DUE_INDEX, 'Limit': limit, 'ScanIndexForward': True,
                'Select': 'SPECIFIC_ATTRIBUTES', 'ProjectionExpression': 'pk, withdrawal_request_id'}
        if cursor is not None:
            if not isinstance(cursor, WithdrawalDueCursor) or cursor.table_name != self.auth_table.name or \
                    cursor.state != state or type(cursor.cutoff) is not int or not 1 <= cursor.cutoff <= cutoff:
                raise ValueError('invalid withdrawal due continuation')
            cutoff = cursor.cutoff
            args['ExclusiveStartKey'] = _due_continuation(cursor.key, state, cutoff)
        args['KeyConditionExpression'] = Key(DISPATCH_STATE).eq(state) & Key('withdrawal_deadline').lte(cutoff)
        page = self.auth_table.query(**args)

        candidates, blocked = [], 0
        for item in page.get('Items', []):
            try:
                pk, request_id = item['pk'], item['withdrawal_request_id']
                if not isinstance(pk, str) or not pk.startswith('USER#'):
                    raise ValueError
                subject = pk.removeprefix('USER#')
                _identity(subject, request_id, cutoff)
                candidates.append(WithdrawalDueCandidate(subject, request_id))
            except (KeyError, TypeError, ValueError):
                blocked += 1
        key = page.get('LastEvaluatedKey')
        next_cursor = WithdrawalDueCursor(self.auth_table.name, state, cutoff,
                                          _due_continuation(key, state, cutoff)) if key else None
        return {'candidates': candidates, 'blocked': blocked, 'next_cursor': next_cursor}

    def dispatch_due_pass(self, *, page_size=20, max_pages_per_state=3):
        """Process a bounded pass across both index partitions without returning identities."""
        if (type(page_size) is not int or not 1 <= page_size <= 100 or
                type(max_pages_per_state) is not int or not 1 <= max_pages_per_state <= 10):
            raise ValueError('invalid withdrawal pass limits')
        cursors = {'DELETING': None, 'PENDING': None}
        seen = set()
        counts = Counter()
        pages = 0
        for _ in range(max_pages_per_state):
            if not cursors:
                break
            for state, cursor in tuple(cursors.items()):
                page = self.discover_due_page(state=state, limit=page_size, cursor=cursor)
                pages += 1
                if page['blocked']:
                    counts['BLOCKED'] += page['blocked']
                for candidate in page['candidates']:
                    key = (candidate.subject, candidate.request_id)
                    if key in seen:
                        continue
                    seen.add(key)
                    try:
                        outcome = self.step(subject=candidate.subject, request_id=candidate.request_id,
                                            indexed_only=True)['state']
                    except (ValueError, WithdrawalConflict, IdentityVaultConflict):
                        outcome = 'BLOCKED'
                    except (BotoCoreError, ClientError):
                        outcome = 'RECONCILIATION_REQUIRED'
                    if outcome not in {'LOCKED', 'STALE', 'NOT_DUE', 'RECOVERY_REQUIRED', 'BLOCKED',
                                       'RECONCILIATION_REQUIRED'}:
                        raise ValueError('unexpected withdrawal pass outcome')
                    counts[outcome] += 1
                if page['next_cursor'] is None:
                    del cursors[state]
                else:
                    cursors[state] = page['next_cursor']
        return {'counts': dict(counts), 'pages': pages, 'truncated': bool(cursors)}

    def scan_page(self, *, limit=20, cursor=None):
        """Process at most one bounded Scan page; empty pages can have a cursor.

        The cursor is transient sensitive worker memory. Its absence only ends
        this scan observation; it is never evidence of completed deletion.
        Storage/service failures propagate without advancing the cursor so the
        caller can retry or restart. Never treat an interrupted scan as done.
        """
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('invalid withdrawal dispatch page size')
        args = {'Limit': limit, 'ConsistentRead': True,
            'ProjectionExpression': 'pk, withdrawal_request_id',
            'FilterExpression': Attr('pk').begins_with('USER#') &
                Attr('withdrawal_status').is_in(['PENDING', 'DELETING']) &
                Attr('withdrawal_deadline').lte(int(self.clock())) & Attr('deletion_lock_request').not_exists()}
        if cursor is not None:
            if not isinstance(cursor, WithdrawalScanCursor) or cursor.table_name != self.auth_table.name or \
                    not isinstance(cursor.key, dict) or set(cursor.key) != {'pk'} or \
                    not isinstance(cursor.key['pk'], str) or not 1 <= len(cursor.key['pk']) <= 2048:
                raise ValueError('invalid withdrawal scan continuation')
            args['ExclusiveStartKey'] = dict(cursor.key)
        page = self.auth_table.scan(**args)
        results = []
        for item in page.get('Items', []):
            try:
                if not isinstance(item, dict):
                    raise ValueError('invalid withdrawal candidate')
                pk, request_id = item['pk'], item['withdrawal_request_id']
                if not isinstance(pk, str) or not pk.startswith('USER#'):
                    raise ValueError('invalid withdrawal candidate')
                results.append(self.step(subject=pk.removeprefix('USER#'), request_id=request_id))
            except (KeyError, ValueError, WithdrawalConflict, IdentityVaultConflict):
                results.append({'state': 'BLOCKED'})
            except (BotoCoreError, ClientError):
                # May have committed. No candidate or completion receipt is
                # emitted; a later pass or guarded recovery must inspect state.
                results.append({'state': 'RECONCILIATION_REQUIRED'})
        key = page.get('LastEvaluatedKey')
        return {'results': results, 'next_cursor': WithdrawalScanCursor(self.auth_table.name, dict(key)) if key else None}
