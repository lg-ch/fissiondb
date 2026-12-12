"""Exact ordered values represented by native anchor metadata tags.

Each declared scalar has 17 hexadecimal prefix tags, including a zero-bit
presence tag. A range is an OR of disjoint prefixes; separate fields are ANDed
by the native filter's group lengths. The encoding uses the sortable uint64
keys shared with the static and SQLite adapters, without decimal rounding.

``encode`` and ``compile`` deliberately process only declared ordered fields.
Their caller handles legacy fields separately and enforces the native limit on
the complete document's tag count. Missing fields produce no tags; callers
which define null as missing must remove None before calling ``encode``.
``decode_tags`` returns timestamps as exact integer UTC microseconds.
"""
from collections.abc import Mapping
import re
import struct

from . import _ordered_meta as ordered


_MAX = (1 << 64) - 1
_SIGN = 1 << 63
_BOUND_OPS = frozenset(('eq', 'gt', 'gte', 'lt', 'lte', 'range'))


def schema(ordered_fields):
    """Canonicalize the schema and ensure every generated tag fits natively."""
    fields = ordered.schema(ordered_fields)
    for name, kind in fields.items():
        if len(_tag(name, kind, 64, _MAX).encode('utf-8')) >= 256:
            raise ValueError('Ordered metadata field name exceeds native tag capacity')
    return fields


def _tag(field, kind, bits, prefix):
    suffix = format(prefix, f'0{bits // 4}x') if bits else ''
    return f'#ord:{field}:{kind}:{bits}:{suffix}'


def _empty(field, kind):
    # Native metadata writes reject every control byte. A nonempty group with
    # this key is therefore false, even on a document without ordered fields.
    return [f'#ord:{field}:{kind}:\x01empty']


def encode(metadata, ordered_fields):
    """Return only declared fields' prefix tags; reject invalid present values."""
    fields = schema(ordered_fields)
    if not isinstance(metadata, Mapping):
        raise TypeError('metadata must be a mapping')
    result = []
    for field, kind in fields.items():
        if field not in metadata:
            continue
        value = int.from_bytes(ordered.key(metadata[field], kind), 'big')
        result.extend(_tag(field, kind, bits, value >> (64 - bits))
                      for bits in range(0, 65, 4))
    return result


def decode_tags(tags, ordered_fields):
    """Decode full keys only, ignoring legacy tags and partial prefix tags.

    Duplicate identical full keys are harmless. Conflicting keys, mismatched
    declared types and noncanonical full keys are rejected as corrupt metadata.
    """
    fields = schema(ordered_fields)
    result = {}
    keys = {}
    for tag in tags:
        if not isinstance(tag, str):
            raise TypeError('metadata tags must be strings')
        if not tag.startswith('#ord:'):
            continue
        parts = tag.split(':', 4)
        if len(parts) < 2 or parts[1] not in fields:
            continue
        field = parts[1]
        kind = fields[field]
        if len(parts) != 5 or parts[2] != kind:
            raise ValueError('Invalid ordered metadata tag')
        if parts[3] != '64':
            continue
        if re.fullmatch(r'[0-9a-f]{16}', parts[4]) is None:
            raise ValueError('Invalid ordered metadata full key')
        raw = bytes.fromhex(parts[4])
        sortable = int.from_bytes(raw, 'big')
        if kind == 'float64':
            bits = sortable ^ _SIGN if sortable & _SIGN else (~sortable & _MAX)
            value = struct.unpack('>d', bits.to_bytes(8, 'big'))[0]
        else:
            value = sortable - _SIGN
        if ordered.key(value, kind) != raw:
            raise ValueError('Noncanonical ordered metadata full key')
        if field in keys and keys[field] != raw:
            raise ValueError('Conflicting ordered metadata full keys')
        keys[field] = raw
        result[field] = value
    return result


def _cover(low, high):
    """Yield the disjoint radix-16 prefix cover of an inclusive uint64 range.

    At most 464 prefixes suffice: 14 middle siblings plus at most 15 siblings
    on either edge at each of the 15 remaining levels. A full-domain range is
    a single zero-bit prefix. [1, 2**64 - 2] attains the 464-prefix bound.
    """
    while low <= high:
        width = 0
        while width < 64:
            size = 1 << (width + 4)
            if low % size or low + size - 1 > high:
                break
            width += 4
        yield 64 - width, low >> width
        low += 1 << width


def _condition(value):
    if isinstance(value, tuple) and value and isinstance(value[0], str):
        if value[0] == 'exists':
            if len(value) != 1:
                raise ValueError('exists requires a one-element tuple')
            return {'exists': True}
        if value[0] == 'range':
            if len(value) != 3:
                raise ValueError('range requires lower and upper endpoints')
            return {'range': value[1:]}
    if not isinstance(value, Mapping):
        return {'in': value} if isinstance(value, (list, tuple)) else {'eq': value}
    if len(value) > 8:
        raise ValueError('At most eight ordered operators are allowed per field')
    condition = {}
    for op, endpoint in value.items():
        op = ordered.ALIASES.get(op, op)
        if op in condition:
            raise ValueError('Duplicate ordered operator alias')
        condition[op] = endpoint
    return condition


def _compile_field(field, kind, value):
    condition = _condition(value)
    if not condition:
        return [_tag(field, kind, 0, 0)]
    if 'exists' in condition:
        # Identity is intentional: 1 must not silently mean exists=True.
        if len(condition) != 1 or condition['exists'] is not True:
            raise ValueError('exists requires True and cannot be combined with other operators')
        return [_tag(field, kind, 0, 0)]
    if 'in' in condition:
        if len(condition) != 1:
            raise ValueError('in cannot be combined with other ordered operators')
        values = condition['in']
        if not isinstance(values, (list, tuple)) or len(values) > 256:
            raise ValueError('in requires a list or tuple of at most 256 values')
        keys = dict.fromkeys(_tag(field, kind, 64, int.from_bytes(ordered.key(v, kind), 'big'))
                             for v in values)
        return list(keys) or _empty(field, kind)
    if any(op not in _BOUND_OPS for op in condition):
        raise ValueError('Unsupported ordered operator')
    low, low_inclusive, high, high_inclusive = ordered.bounds(condition, kind)
    low = 0 if low is None else int.from_bytes(low, 'big') + (not low_inclusive)
    high = _MAX if high is None else int.from_bytes(high, 'big') - (not high_inclusive)
    if low > high:
        return _empty(field, kind)
    return [_tag(field, kind, bits, prefix) for bits, prefix in _cover(low, high)]


def compile(where, ordered_fields):
    """Return (flat keys, OR-group lengths) for declared fields in ``where``.

    Scalars mean equality; lists and tuples mean IN. Dictionary comparisons
    support eq/gt/gte/lt/lte (and symbolic aliases), inclusive range, IN and
    exists=True. Empty dictionaries mean presence. Legacy range/exists tuples
    are also accepted, with reversed ranges remaining empty. Missing values
    never satisfy an ordered condition, including an unbounded one.
    """
    fields = schema(ordered_fields)
    if where is None:
        return [], []
    if not isinstance(where, Mapping):
        raise TypeError('where must be a mapping')
    flat = []
    groups = []
    for field, value in where.items():
        if field not in fields:
            continue
        keys = _compile_field(field, fields[field], value)
        flat.extend(keys)
        groups.append(len(keys))
    return flat, groups
