"""Observe records remaining in partitions from a verified AI inventory."""

import re
from itertools import islice

from boto3.dynamodb.conditions import Key

from .customer_chat_registry_keys import is_chat_execution_partition
from .legacy_tenant_inventory import observe_active_markers


class TenantDeletionResidual:
    def __init__(self, *, capture, vault_table):
        self.capture = capture
        self.source = capture.source_table
        self.progress = capture.progress_store
        self.vault = vault_table
        if vault_table.name in {self.source.name, self.progress.auth_table, self.progress.registry_table,
                               self.progress.progress_table}:
            raise ValueError('AI residual check requires an independent vault table')

    @staticmethod
    def _has_rows(table, partition):
        response = table.query(KeyConditionExpression=Key('pk').eq(partition),
                               ProjectionExpression='pk, sk', ConsistentRead=True, Limit=1)
        items = response.get('Items')
        if (not isinstance(items, list) or len(items) > 1
                or (not items and response.get('LastEvaluatedKey'))):
            raise ValueError('invalid AI residual query response')
        if not items:
            return False
        row, = items
        if not isinstance(row, dict) or row.get('pk') != partition or not isinstance(row.get('sk'), str) or not row['sk']:
            raise ValueError('AI residual query returned a different partition')
        return True

    def _active(self, subject, request_id):
        observation = observe_active_markers(self.source, self.progress.client,
            auth_table=self.progress.auth_table, deletion_registry_table=self.progress.registry_table,
            tenant=subject, request_id=request_id)
        if observation not in {'PRESENT', 'CLEAR'}:
            raise ValueError('invalid active execution observation')
        return observation == 'PRESENT'

    def observe_slice(self, *, subject, request_id, start, limit):
        """Check captured partitions without issuing a deletion attestation."""
        if type(start) is not int or not 0 <= start < 10**12 or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('invalid AI residual observation range')
        scope = {'subject': subject, 'request_id': request_id}
        fence = self.capture.scoped_fence(**scope)
        targets = list(islice(self.capture.partitions(**scope), start, start + limit + 1))
        if start and not targets:
            raise ValueError('AI residual observation starts beyond the inventory')
        residual = self._active(subject, request_id)
        for target in targets[:limit]:
            partition = target.partition
            if not (re.fullmatch(r'(EXEC|CREDENTIAL|CONSENT|QUOTE)#[A-Za-z0-9_-]{1,128}', partition)
                    or is_chat_execution_partition(partition)
                    or re.fullmatch(r'LIMIT#[0-9]{4}-(0[1-9]|1[0-2])#TENANT#' + re.escape(subject), partition)):
                raise ValueError('invalid AI residual partition')
            source_has_rows = self._has_rows(self.source, partition)
            vault_has_rows = partition.startswith('CREDENTIAL#') and self._has_rows(self.vault, partition)
            residual |= source_has_rows or vault_has_rows
        residual |= self._active(subject, request_id)
        if self.capture.scoped_fence(**scope) != fence:
            raise ValueError('AI inventory writer fence changed')
        return {
            'checked_partitions': min(len(targets), limit),
            'next_index': start + limit if len(targets) > limit else None,
            'residual_found': residual,
        }
