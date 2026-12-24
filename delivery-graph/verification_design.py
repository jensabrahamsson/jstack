"""Structural validation for a caller-bound verification design."""
import re

_FIELDS = frozenset(('id', 'source', 'entrypoint', 'valid', 'change',
                     'expected_valid', 'expected_invalid', 'observable', 'test', 'layer'))
_PLACEHOLDER = re.compile(r'^(?:todo|tbd|placeholder|n/?a|\.\.\.|<[^>]+>)$', re.I)
_DIGEST = re.compile(r'[0-9a-f]{64}\Z')


def validate_design(plan: dict, required_ids: list[str], inputs_sha256: str) -> None:
    """Raise ValueError unless the plan exactly covers the caller's frozen inputs."""
    if not isinstance(inputs_sha256, str) or not _DIGEST.fullmatch(inputs_sha256):
        raise ValueError('invalid inputs digest')
    if (not isinstance(required_ids, list) or not required_ids or
            any(not isinstance(i, str) or not i.strip() for i in required_ids) or
            len(set(required_ids)) != len(required_ids)):
        raise ValueError('invalid required ids')
    if not isinstance(plan, dict) or set(plan) != {'version', 'inputs_sha256', 'rows'}:
        raise ValueError('invalid plan fields')
    if type(plan['version']) is not int or plan['version'] != 1 or plan['inputs_sha256'] != inputs_sha256:
        raise ValueError('invalid version or inputs digest')
    if not isinstance(plan['rows'], list):
        raise ValueError('rows must be a list')
    ids = []
    for row in plan['rows']:
        if not isinstance(row, dict) or set(row) != _FIELDS:
            raise ValueError('invalid row fields')
        if any(not isinstance(v, str) or not v.strip() or _PLACEHOLDER.fullmatch(v.strip())
               for v in row.values()):
            raise ValueError('empty or placeholder row field')
        if row['layer'] not in ('unit', 'component', 'system', 'architecture', 'operations'):
            raise ValueError('invalid layer')
        ids.append(row['id'])
    if len(ids) != len(set(ids)) or set(ids) != set(required_ids):
        raise ValueError('rows must cover required ids exactly once')
