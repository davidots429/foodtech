"""Bounded cleanup for one captured meal; META and listing are retained.

An authorized deletion worker must first capture all targets and stop writers.
META_ONLY is an observation, not proof of deletion or ownership of source data.
"""
import re
from datetime import datetime, timedelta, timezone
from uuid import UUID

from .subject_identity import valid_subject

from boto3.dynamodb.conditions import Key
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError
from foodtech_contracts.combi_history_witness import canonical_uuid, history_integer

from .combi_refresh_keys import DEPENDENCY, DIRTY, refresh_partition
from .condition_profile_deletion import ProfileDeletionConflict
from .cooking_store import meal_aggregate_shard


def _one_refresh_record(source_table, pk):
    page = source_table.query(KeyConditionExpression=Key('pk').eq(pk), ConsistentRead=True, Limit=1)
    rows = page.get('Items')
    if not isinstance(rows, list) or len(rows) > 1 or (not rows and page.get('LastEvaluatedKey') is not None):
        raise ValueError('invalid meal refresh partition page')
    if not rows:
        return None
    row = rows[0]
    sk = row.get('sk') if isinstance(row, dict) and row.get('pk') == pk else None
    if not isinstance(sk, str) or (sk != DIRTY and not re.fullmatch(DEPENDENCY + r'[0-9a-f]{64}', sk)):
        raise ValueError('unknown meal refresh record')
    return sk


def delete_one_meal_record(*, source_table, progress_store, cipher, subject, request_id, meal_id):
    try:
        if not valid_subject(subject) or str(UUID(request_id)) != request_id or not isinstance(meal_id, str) or \
                not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', meal_id):
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise ValueError('invalid meal deletion scope') from None
    if source_table.table_arn != getattr(cipher, 'source_table_arn', None) or source_table.name in {
            progress_store.auth_table, progress_store.registry_table, progress_store.progress_table}:
        raise ValueError('meal source does not match deletion scope')
    progress_store.load_checkpoint(cipher=cipher, subject=subject, request_id=request_id, domain='MEAL_PARTITION')
    pk = f'SCOPE#USER#{subject}#COMBI_MEAL#{meal_id}'
    page = source_table.query(KeyConditionExpression=Key('pk').eq(pk), ConsistentRead=True, Limit=2)
    rows = page.get('Items')
    if not isinstance(rows, list) or not 1 <= len(rows) <= 2:
        raise ValueError('meal partition unavailable')
    keys = []
    for row in rows:
        if not isinstance(row, dict) or row.get('pk') != pk or not isinstance(row.get('sk'), str) or \
                not 1 <= len(row['sk']) <= 1024 or row['sk'] in keys:
            raise ValueError('invalid meal partition page')
        keys.append(row['sk'])
    candidates = [sk for sk in keys if sk != 'META']
    if candidates:
        target_pk, target_sk = pk, candidates[0]
    else:
        if page.get('LastEvaluatedKey') is not None or rows[0].get('meal_batch_id') != meal_id:
            raise ValueError('meal partition unavailable')
        # Legacy IDs predate this UUID-only namespace. No speculative key
        # derivation or deletion for records outside the captured meal.
        if not canonical_uuid(meal_id):
            return {'state': 'META_ONLY', 'removed': False}
        target_pk = refresh_partition(pk)
        target_sk = _one_refresh_record(source_table, target_pk)
        if target_sk is None:
            return {'state': 'META_ONLY', 'removed': False}
    _delete_locked(source_table, progress_store, subject, request_id, pk, meal_id, target_pk, target_sk)
    return {'state': 'IN_PROGRESS', 'removed': True}


def _delete_refresh_orphan(source_table, progress_store, subject, request_id, meal_id, sk):
    if not valid_subject(subject) or not canonical_uuid(request_id) or not canonical_uuid(meal_id):
        raise ValueError('invalid orphan refresh scope')
    pk = f'SCOPE#USER#{subject}#COMBI_MEAL#{meal_id}'
    target_pk = refresh_partition(pk)
    row = source_table.get_item(Key={'pk': target_pk, 'sk': sk}, ConsistentRead=True).get('Item')
    if type(row) is not dict or (row.get('pk'), row.get('sk')) != (target_pk, sk):
        return False
    try:
        if sk == DIRTY:
            required = {'pk', 'sk', 'version', 'state', 'aggregate_refresh_shard'}
            if set(row) not in (required, required | {'cursor'}) or row['state'] != 'PENDING' or \
                    row['aggregate_refresh_shard'] != meal_aggregate_shard(pk) or \
                    ('cursor' in row and (type(row['cursor']) is not str or
                                         not re.fullmatch(r'[0-9a-f]{64}', row['cursor']))):
                return False
            history_integer(row['version'])
        elif type(sk) is str and re.fullmatch(DEPENDENCY + r'[0-9a-f]{64}', sk):
            from .assessment_aggregate import _hash

            if set(row) != {'pk', 'sk', 'group_id', 'selection'} or row['group_id'] != sk[len(DEPENDENCY):] or \
                    type(row['selection']) is not dict:
                return False
            selection = row['selection']
            if set(selection) != {'meal_ids', 'menu', 'equipment_size', 'recipe_version', 'load_band',
                                  'period_start', 'period_end', 'load_rule_version'} or \
                    not all(type(selection[field]) is str for field in set(selection) - {'meal_ids'}) or \
                    selection['menu'] not in ('RICE', 'MACKEREL') or \
                    selection['equipment_size'] not in ('MEDIUM_FIXED_RACK_10', 'LARGE_ROLL_IN_RACK_20') or \
                    selection['load_band'] not in ('PARTIAL', 'REFERENCE', 'OVER_RECOMMENDED') or \
                    selection['load_rule_version'] != 'combi-quality-load-v1' or \
                    not 1 <= len(selection['recipe_version']) <= 80 or \
                    selection['recipe_version'].strip() != selection['recipe_version']:
                return False
            start, end = (datetime.fromisoformat(selection[field]) for field in ('period_start', 'period_end'))
            if any(value.tzinfo != timezone.utc or value.isoformat() != selection[field]
                   for field, value in (('period_start', start), ('period_end', end))) or \
                    not start < end <= start + timedelta(days=366):
                return False
            meals = selection['meal_ids']
            if type(meals) is not list or not 1 <= len(meals) <= 20 or not all(map(canonical_uuid, meals)) or \
                    sorted(set(meals)) != meals or meal_id not in meals or _hash(selection) != row['group_id']:
                return False
        else:
            return False
    except (ValueError, TypeError, ArithmeticError):
        return False
    try:
        _delete_locked(source_table, progress_store, subject, request_id, pk, meal_id, target_pk, sk, orphan=row)
    except ProfileDeletionConflict:
        return False
    return True


def _delete_locked(source_table, progress_store, subject, request_id, pk, meal_id, target_pk, target_sk, *, orphan=None):
    serializer = TypeSerializer()

    def encode(values):
        return {key: serializer.serialize(value) for key, value in values.items()}

    parent = {'TableName': source_table.name, 'Key': encode({'pk': pk, 'sk': 'META'}),
              'ConditionExpression': 'meal_batch_id = :id', 'ExpressionAttributeValues': encode({':id': meal_id})}
    deletion = {'TableName': source_table.name, 'Key': encode({'pk': target_pk, 'sk': target_sk}),
                'ConditionExpression': 'attribute_exists(pk)'}
    if orphan is not None:
        parent['ConditionExpression'] = 'attribute_not_exists(pk)'
        del parent['ExpressionAttributeValues']
        fields = sorted(set(orphan) - {'pk', 'sk'})
        names = {f'#f{i}': field for i, field in enumerate(fields)}
        values = {f':v{i}': orphan[field] for i, field in enumerate(fields)}
        comparisons = [f'#f{i} = :v{i}' for i in range(len(fields))]
        if target_sk == DIRTY and 'cursor' not in orphan:
            names['#cursor'] = 'cursor'
            comparisons.append('attribute_not_exists(#cursor)')
        deletion.update(ConditionExpression=' AND '.join(comparisons), ExpressionAttributeNames=names,
                        ExpressionAttributeValues=encode(values))
    actions = [
        {'ConditionCheck': {'TableName': progress_store.auth_table, 'Key': encode({'pk': f'USER#{subject}'}),
            'ConditionExpression': 'deletion_lock_request = :request AND suspended = :yes',
            'ExpressionAttributeValues': encode({':request': request_id, ':yes': True})}},
        {'ConditionCheck': {'TableName': progress_store.registry_table,
            'Key': encode({'pk': 'REGISTRY', 'sk': f'REQ#{request_id}'}),
            'ConditionExpression': '#status = :active', 'ExpressionAttributeNames': {'#status': 'status'},
            'ExpressionAttributeValues': encode({':active': 'DELETING'})}},
        {'ConditionCheck': parent},
        {'Delete': deletion},
    ]
    if orphan is not None:
        registry = actions[1]['ConditionCheck']
        registry['ConditionExpression'] += ' AND request_id = :request AND attribute_not_exists(reconciliation_hold_until)'
        registry['ExpressionAttributeValues'].update(encode({':request': request_id}))
        for action in actions:
            next(iter(action.values()))['ReturnValuesOnConditionCheckFailure'] = 'NONE'
    try:
        progress_store.client.transact_write_items(TransactItems=actions)
    except ClientError as exc:
        if exc.response.get('Error', {}).get('Code') == 'TransactionCanceledException' and any(
                reason.get('Code') == 'ConditionalCheckFailed' for reason in (exc.response.get('CancellationReasons') or [])):
            raise ProfileDeletionConflict from exc
        raise
