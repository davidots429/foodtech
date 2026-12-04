"""Observe subject-scoped meal records, including records without META.

Scans are not snapshots or account-deletion evidence. An authenticated worker
must stop writers and verify all other stores and indexes separately.
"""
import re

from .subject_identity import valid_subject

from boto3.dynamodb.conditions import Attr
from foodtech_contracts.combi_history_witness import canonical_uuid

from .legacy_profile_scan import LegacyProfilePage
from .combi_refresh_keys import DEPENDENCY, DIRTY
from .meal_partition_deletion import _delete_refresh_orphan
from .profile_deletion_residual import ProfileResidualScan


class MealResidualScan(ProfileResidualScan):
    DOMAIN = 'MEAL_RESIDUAL'
    INCLUDE_META = False
    INCLUDE_REFRESH = False

    def _scan(self, *, subject, limit, checkpoint):
        try:
            if not valid_subject(subject) or type(limit) is not int or not 1 <= limit <= 100:
                raise ValueError
        except (TypeError, ValueError, AttributeError):
            raise ValueError('invalid meal residual scope') from None
        self.inventory._cursor(checkpoint)
        prefix = f'SCOPE#USER#{subject}#COMBI_MEAL#'
        condition = Attr('pk').begins_with(prefix)
        if not self.INCLUDE_META:
            condition = condition & Attr('sk').ne('META')
        refresh_prefix = f'SCOPE#USER#{subject}#COMBI_REFRESH#'
        if self.INCLUDE_REFRESH:
            condition = condition | Attr('pk').begins_with(refresh_prefix)
        args = {'FilterExpression': condition, 'ProjectionExpression': 'pk, sk',
                'ConsistentRead': True, 'Limit': limit}
        if checkpoint is not None:
            args['ExclusiveStartKey'] = checkpoint
        page = self.source_table.scan(**args)
        rows, count = page.get('Items'), page.get('ScannedCount')
        if not isinstance(rows, list) or type(count) is not int or not 0 <= count <= limit:
            raise ValueError('invalid meal residual page')
        refs = []
        for row in rows:
            try:
                pk, sk = row['pk'], row['sk']
                if not isinstance(pk, str) or not isinstance(sk, str) or not 1 <= len(sk) <= 1024:
                    raise ValueError
                if pk.startswith(prefix) and re.fullmatch(r'[A-Za-z0-9_-]{1,128}', pk[len(prefix):]):
                    if not self.INCLUDE_META and sk == 'META':
                        raise ValueError
                    refs.append((pk[len(prefix):], sk))
                elif self.INCLUDE_REFRESH and pk.startswith(refresh_prefix) and canonical_uuid(pk[len(refresh_prefix):]):
                    # Count even unexpected sort keys as residuals. The scan is
                    # never permission to repair or delete an unowned orphan.
                    refs.append(('#COMBI_REFRESH#' + pk[len(refresh_prefix):], sk))
                else:
                    raise ValueError
            except (KeyError, TypeError, ValueError):
                raise ValueError('invalid meal residual record') from None
        cursor = page.get('LastEvaluatedKey')
        self.inventory._cursor(cursor)
        return LegacyProfilePage(tuple(refs), cursor, count)

    def repair_one(self, **_kwargs):
        raise ValueError('meal residual repair requires separate ownership verification')


class MealFinalResidualScan(MealResidualScan):
    # Old checkpoints did not cover the new refresh namespace.
    DOMAIN = 'MEAL_FINAL_RESIDUAL_V2'
    INCLUDE_META = True
    INCLUDE_REFRESH = True

    def repair_one(self, *, subject, request_id, limit):
        """Delete only a re-observed derived orphan from the recorded dirty page.

        The coordinator calls this under guarded recovery and the writer fence.
        The checkpoint stays dirty at the same cursor, including after success.
        """
        old, _ = self._checkpoint(subject, request_id)
        if not old['residual'] or old['complete']:
            raise ValueError('no recorded meal residual')
        page = self._scan(subject=subject, limit=limit, checkpoint=old['cursor'])
        if page.checkpoint is not None and page.checkpoint == old['cursor']:
            raise ValueError('nonadvancing meal orphan scan')
        if not page.references:
            return {'removed': False}
        kind, sk = page.references[0]
        prefix = '#COMBI_REFRESH#'
        if not kind.startswith(prefix) or (sk != DIRTY and not re.fullmatch(DEPENDENCY + r'[0-9a-f]{64}', sk)):
            return {'removed': False}
        return {'removed': _delete_refresh_orphan(
            self.source_table, self.progress_store, subject, request_id, kind[len(prefix):], sk)}
