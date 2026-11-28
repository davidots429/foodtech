"""Prepare and delete an encrypted credential target under a verified writer fence.

An authenticated worker must first quiesce all customer executions and verify
legacy reservations. The internal caller verifies execution quiescence and the
paired delete transaction rechecks the exact authorization and both records.
"""
import json
import re

from .legacy_tenant_inventory import VaultLocation, delete_credential_pair, resolve_credential_vault


class CredentialDeletionPlan:
    def __init__(self, *, capture, progress_store, cipher, source_table, vault_table):
        if capture.progress_store is not progress_store or capture.cipher is not cipher or \
                capture.source_table is not source_table or source_table.name == vault_table.name or \
                vault_table.name in {progress_store.auth_table, progress_store.registry_table, progress_store.progress_table}:
            raise ValueError('invalid credential planning dependencies')
        self.capture, self.progress_store, self.cipher = capture, progress_store, cipher
        self.source_table, self.vault_table = source_table, vault_table

    def observe_readiness(self, *, observer, subject, request_id, index):
        """Recheck metadata and execution state without authorizing deletion."""
        if observer.capture is not self.capture or observer.progress_store is not self.progress_store or \
                observer.source_table is not self.source_table:
            raise ValueError('execution observer does not match credential plan')
        _, plan, _ = self._prepare(subject=subject, request_id=request_id, index=index)
        location = resolve_credential_vault(self.source_table, self.vault_table, tenant=subject,
                                             credential_id=plan['partition'].removeprefix('CREDENTIAL#'))
        if location.key['pk'] != plan['partition'] or location.tenant_pseudonym != plan['tenant_pseudonym']:
            raise ValueError('credential metadata changed')
        result = observer.observe(subject=subject, request_id=request_id)
        if not isinstance(result, dict) or result.get('observation') not in {'BLOCKED', 'CLEAR_OBSERVED'}:
            raise ValueError('invalid execution observation')
        # An execution check may take multiple pages. Reject a changed target
        # before returning; final deletion must still repeat transactional guards.
        after = resolve_credential_vault(self.source_table, self.vault_table, tenant=subject,
                                          credential_id=plan['partition'].removeprefix('CREDENTIAL#'))
        if after.key != location.key or after.tenant_pseudonym != location.tenant_pseudonym:
            raise ValueError('credential metadata changed')
        return {'index': index, 'observation': result['observation']}

    def prepare(self, *, subject, request_id, index):
        _, _, version = self._prepare(subject=subject, request_id=request_id, index=index)
        return {'index': index, 'state': 'PREPARED', 'version': version}

    def _prepare(self, *, subject, request_id, index, fence=None):
        if type(index) is not int or not 0 <= index < 10**12:
            raise ValueError('invalid credential inventory index')
        target = next((target for n, target in enumerate(self.capture.partitions(
            subject=subject, request_id=request_id)) if n == index), None)
        if target is None or not re.fullmatch(r'CREDENTIAL#[A-Za-z0-9_-]{1,128}', target.partition):
            raise ValueError('credential inventory target unavailable')
        vault_arn = getattr(self.vault_table, 'table_arn', None)
        if not isinstance(vault_arn, str) or not re.fullmatch(
                r'arn:aws:dynamodb:ap-southeast-2:[0-9]{12}:table/[A-Za-z0-9_.-]{3,255}', vault_arn) or \
                vault_arn.split(':')[4] != self.cipher.source_table_arn.split(':')[4]:
            raise ValueError('invalid credential vault scope')
        domain = f'AI_CREDENTIAL_{index:012d}' if fence is None else f'AI_CRED_{fence.binding}_{index:012d}'
        scope = {'subject': subject, 'request_id': request_id, 'domain': domain}
        previous = self.progress_store.load_checkpoint(cipher=self.cipher, **scope)
        if previous is not None:
            try:
                plan = json.loads(previous['checkpoint'])
                version = previous['version']
                allowed = {('IN_PROGRESS', 1)} if fence is None else {('IN_PROGRESS', 1), ('VERIFYING', 2)}
                if type(version) is not int or (previous['state'], version) not in allowed or \
                        set(plan) != {'schema', 'partition', 'vault_arn', 'tenant_pseudonym'} or \
                        plan['schema'] != 1 or plan['partition'] != target.partition or plan['vault_arn'] != vault_arn or \
                        not isinstance(plan['tenant_pseudonym'], str) or not 1 <= len(plan['tenant_pseudonym']) <= 256:
                    raise ValueError
            except (ValueError, KeyError, TypeError, UnicodeError):
                raise ValueError('invalid credential deletion plan') from None
            return scope, plan, version
        location = resolve_credential_vault(self.source_table, self.vault_table, tenant=subject,
                                            credential_id=target.partition.removeprefix('CREDENTIAL#'))
        plan = {'schema': 1, 'partition': location.key['pk'], 'vault_arn': vault_arn,
                'tenant_pseudonym': location.tenant_pseudonym}
        raw = self._pack(plan)
        if fence is not None:
            self._require_fence(subject, request_id, fence)
        version = self.progress_store.save_checkpoint(cipher=self.cipher, **scope, expected_version=0,
                                                      state='IN_PROGRESS', checkpoint=raw)
        return scope, plan, version

    @staticmethod
    def _pack(plan):
        return json.dumps(plan, ensure_ascii=True, sort_keys=True, separators=(',', ':')).encode('ascii')

    def _require_fence(self, subject, request_id, fence):
        if fence is None or self.capture.scoped_fence(subject=subject, request_id=request_id) != fence:
            raise ValueError('matching AI inventory writer fence required for credential deletion')

    def remove_pair(self, *, subject, request_id, index, fence):
        self._require_fence(subject, request_id, fence)
        scope, plan, version = self._prepare(subject=subject, request_id=request_id, index=index, fence=fence)
        key = {'pk': plan['partition'], 'sk': 'META'}
        client = self.progress_store.client
        self._require_fence(subject, request_id, fence)
        if version == 1:
            location = VaultLocation(key, plan['tenant_pseudonym'])
            delete_credential_pair(client, auth_table=self.progress_store.auth_table,
                registry_table=self.source_table.name, vault_table=self.vault_table.name,
                deletion_registry_table=self.progress_store.registry_table,
                tenant=subject, request_id=request_id, location=location, fence=fence)
        encoded_key = {name: {'S': value} for name, value in key.items()}
        response = client.transact_get_items(TransactItems=[
            {'Get': {'TableName': table, 'Key': encoded_key, 'ProjectionExpression': 'pk'}}
            for table in (self.source_table.name, self.vault_table.name)
        ])
        rows = response.get('Responses')
        if not isinstance(rows, list) or len(rows) != 2 or any(
                item is not None and item not in ({}, {'Item': {}}) for item in rows):
            raise ValueError('credential pair absence could not be verified')
        self._require_fence(subject, request_id, fence)
        if version == 1:
            version = self.progress_store.save_checkpoint(cipher=self.cipher, **scope, expected_version=1,
                                                          state='VERIFYING', checkpoint=self._pack(plan))
        self._require_fence(subject, request_id, fence)
        return {'index': index, 'state': 'VERIFYING', 'version': version}
