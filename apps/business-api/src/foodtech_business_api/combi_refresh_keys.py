"""Separate mutable refresh metadata from canonical Combi evidence."""
import re
from uuid import UUID

DIRTY = 'MEAL_AGGREGATE#DIRTY'
DEPENDENCY = 'MEAL_AGGREGATE#DEP#'
_MEAL = re.compile(r'SCOPE#USER#([A-Za-z0-9_-]{1,128})#COMBI_MEAL#([A-Za-z0-9_-]{1,128})')
_REFRESH = re.compile(r'SCOPE#USER#([A-Za-z0-9_-]{1,128})#COMBI_REFRESH#([A-Za-z0-9_-]{1,128})')


def _parse(pattern, key):
    match = pattern.fullmatch(key) if type(key) is str else None
    if match is None:
        raise ValueError('invalid scoped Combi refresh partition')
    return match.groups()


def refresh_partition(meal_pk: str) -> str:
    owner, meal = meal_scope(meal_pk)
    return f'SCOPE#USER#{owner}#COMBI_REFRESH#{meal}'


def meal_partition(refresh_pk: str) -> str:
    owner, meal = _parse(_REFRESH, refresh_pk)
    canonical = f'SCOPE#USER#{owner}#COMBI_MEAL#{meal}'
    meal_scope(canonical)
    return canonical


def meal_scope(key: str) -> tuple[str, UUID]:
    owner, meal = _parse(_MEAL, key)
    value = UUID(meal)
    if str(value) != meal:
        raise ValueError('canonical meal UUID required')
    return owner, value
