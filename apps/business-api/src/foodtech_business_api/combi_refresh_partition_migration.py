"""Bounded, opt-in offline cutover primitives. No default client or deployment.

Stop all old writers and both refresh runners before inventory or movement.
Complete a second bounded base-table pass and GSI reconciliation before enabling
the new runtime. A scan alone never proves quiescence.
"""
from decimal import Decimal
import re
from uuid import uuid4

from boto3.dynamodb.conditions import Attr, Key
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError

from .assessment_aggregate import _hash
from .combi_refresh_keys import DEPENDENCY, DIRTY, meal_partition, meal_scope, refresh_partition
from .cooking_store import Conflict, meal_aggregate_shard


def _integer(value, *, minimum):
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)) or \
            isinstance(value, Decimal) and not value.is_finite() or int(value) != value or not minimum <= value < 2**63:
        raise ValueError('invalid migration version')
    return int(value)


def _item(values):
    serializer = TypeSerializer()
    return {key:serializer.serialize(value) for key,value in values.items()}


def _move_shape(row, meal_version):
    if type(row) is not dict:
        raise ValueError('invalid legacy derived record')
    pk, sk = row.get('pk'), row.get('sk')
    owner, meal = meal_scope(pk)
    new = {**row, 'pk': refresh_partition(pk)}
    if sk == DIRTY:
        if set(row) - {'pk','sk','state','version','cursor','aggregate_refresh_shard'} or \
                row.get('state') != 'PENDING' or _integer(row.get('version'),minimum=1) != meal_version or \
                ('aggregate_refresh_shard' in row and row['aggregate_refresh_shard'] != meal_aggregate_shard(pk)) or \
                ('cursor' in row and (type(row['cursor']) is not str or not re.fullmatch('[a-f0-9]{64}',row['cursor']))):
            raise ValueError('invalid legacy dirty marker')
        new.pop('cursor',None)
        new['aggregate_refresh_shard'] = meal_aggregate_shard(pk)
    else:
        group = row.get('group_id')
        if set(row) != {'pk','sk','group_id','selection'} or type(group) is not str or not re.fullmatch('[a-f0-9]{64}',group) or \
                sk != DEPENDENCY + group or type(row.get('selection')) is not dict or \
                type(row['selection'].get('meal_ids')) is not list or str(meal) not in row['selection']['meal_ids']:
            raise ValueError('invalid legacy dependency')
        # A self-consistent hash is not proof this is a supported, canonical selection.
        from fastapi import HTTPException
        from .combi_quality_aggregate import MealAggregateRequest, _canonical_meal_selection

        canonical = row['selection']
        try:
            request = MealAggregateRequest.model_validate({key: value for key, value in canonical.items()
                                                           if key != 'load_rule_version'})
            if _canonical_meal_selection(request) != canonical:
                raise ValueError('unsupported legacy dependency selection')
        except (ValueError, HTTPException) as exc:
            raise ValueError('invalid legacy dependency selection') from exc
        if _hash(row['selection']) != group:
            raise ValueError('legacy dependency selection digest mismatch')
    return owner, str(meal), new


def legacy_refresh_page(table, *, cursor=None, limit=100):
    """Inventory legacy DIRTY (indexed or not) and DEP on the base table."""
    if type(limit) is not int or not 1 <= limit <= 1000 or \
            (cursor is not None and (type(cursor) is not dict or set(cursor) != {'pk','sk'} or
                                     any(type(value) is not str for value in cursor.values()))):
        raise ValueError('invalid legacy refresh inventory page')
    # Filter by kind first, then classify the physical partition. This also
    # detects malformed legacy entries rather than silently ignoring them.
    args = dict(ConsistentRead=True,Limit=limit,
                FilterExpression=Attr('sk').eq(DIRTY) | Attr('sk').begins_with(DEPENDENCY))
    if cursor is not None:
        args['ExclusiveStartKey'] = cursor
    page = table.scan(**args)
    rows = page.get('Items')
    if type(rows) is not list or len(rows) > limit:
        raise ValueError('invalid legacy refresh inventory response')
    found = []
    for row in rows:
        if type(row) is not dict or type(row.get('sk')) is not str or \
                (row['sk'] != DIRTY and not row['sk'].startswith(DEPENDENCY)):
            raise ValueError('unexpected legacy refresh inventory row')
        try:
            meal_scope(row.get('pk'))
        except ValueError:
            meal_scope(meal_partition(row.get('pk')))
        else:
            found.append(row)
    next_cursor = page.get('LastEvaluatedKey')
    if next_cursor is not None and (type(next_cursor) is not dict or set(next_cursor) != {'pk','sk'} or
                                    any(type(v) is not str for v in next_cursor.values()) or next_cursor == cursor):
        raise ValueError('legacy refresh inventory did not advance')
    return {'rows':found,'next_cursor':next_cursor}


def move_legacy_row(table, client, *, auth_table, row, expected_epoch, meal_version):
    """Move one exact row in a single guarded transaction, never overwrite data.

    The dedicated operator must move all DEP rows for a meal before DIRTY.
    After lost response, reread old and new keys and reconcile, do not replay.
    """
    if auth_table != 'foodtech-auth-sessions-dev' or table.name != 'foodtech-cooking-jobs-dev':
        raise ValueError('reviewed development authentication and cooking tables required')
    epoch = _integer(expected_epoch, minimum=0)
    version = _integer(meal_version, minimum=1)
    owner, meal, new = _move_shape(row,version)
    pk, sk = row['pk'], row['sk']
    if sk == DIRTY:
        old_deps = table.query(ConsistentRead=True,Limit=1,ProjectionExpression='pk, sk',
            KeyConditionExpression=Key('pk').eq(pk) & Key('sk').begins_with(DEPENDENCY))
        if old_deps.get('Items') != [] or old_deps.get('LastEvaluatedKey') is not None:
            raise Conflict('move this meal’s legacy dependencies first')
    fields = sorted(set(row) - {'pk','sk'})
    if sk == DIRTY:
        absent = sorted({'cursor','aggregate_refresh_shard'} - set(row))
    else:
        absent = []
    names = {f'#f{i}':name for i,name in enumerate(fields)}
    values = {f':v{i}':row[name] for i,name in enumerate(fields)}
    clauses=[f'#f{i} = :v{i}' for i in range(len(fields))]
    for i,name in enumerate(absent):
        names[f'#a{i}']=name
        clauses.append(f'attribute_not_exists(#a{i})')
    actions=[
      {'ConditionCheck':{'TableName':auth_table,'Key':_item({'pk':'USER#'+owner}),
        'ConditionExpression':'#epoch = :epoch AND (attribute_not_exists(suspended) OR suspended = :false) AND attribute_not_exists(deletion_lock_request)',
        'ExpressionAttributeNames':{'#epoch':'epoch'},'ExpressionAttributeValues':_item({':epoch':epoch,':false':False})}},
      {'ConditionCheck':{'TableName':table.name,'Key':_item({'pk':pk,'sk':'META'}),
        'ConditionExpression':'meal_batch_id = :meal AND #version = :version',
        'ExpressionAttributeNames':{'#version':'version'},'ExpressionAttributeValues':_item({':meal':meal,':version':version})}},
      {'Put':{'TableName':table.name,'Item':_item(new),'ConditionExpression':'attribute_not_exists(pk)'}},
      {'Delete':{'TableName':table.name,'Key':_item({'pk':pk,'sk':sk}),
        'ConditionExpression':' AND '.join(clauses),'ExpressionAttributeNames':names,'ExpressionAttributeValues':_item(values)}},
    ]
    for action in actions:
        next(iter(action.values()))['ReturnValuesOnConditionCheckFailure'] = 'NONE'
    try:
        client.transact_write_items(ClientRequestToken=str(uuid4()),TransactItems=actions)
    except ClientError as exc:
        if exc.response.get('Error',{}).get('Code') == 'TransactionCanceledException':
            raise Conflict('legacy refresh row or destination changed') from None
        raise
    return {'kind':'DIRTY' if sk==DIRTY else 'DEPENDENCY','moved':True}
