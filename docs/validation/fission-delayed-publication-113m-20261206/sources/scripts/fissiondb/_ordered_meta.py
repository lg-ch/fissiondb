"""Exact ordered metadata keys for SQLite, matching static range API semantics.

All stored keys are eight-byte big-endian BLOBs: SQLite's byte ordering then
matches signed int64, UTC microseconds or finite float64 ordering. There is no
decimal quantization. Parity with the static adapter is checked in tests.
"""
from collections.abc import Mapping
import datetime as dt
import math
import operator
import re
import struct

KINDS = {'int64', 'float64', 'timestamp'}
ALIASES = {'<': 'lt', '<=': 'lte', '>': 'gt', '>=': 'gte', '==': 'eq'}
EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
MASK64, SIGN64 = (1 << 64) - 1, 1 << 63


def _boolean(value):
    return isinstance(value, bool) or getattr(getattr(value, 'dtype', None), 'kind', None) == 'b'


def integer(value):
    if _boolean(value):
        raise TypeError('A boolean is not an ordered number')
    try:
        value = operator.index(value)
    except TypeError:
        raise TypeError('Expected signed int64 without float conversion') from None
    if not -(1 << 63) <= value < (1 << 63):
        raise ValueError('Value is outside signed int64')
    return value


def timestamp_us(value):
    if isinstance(value, str):
        if re.search(r'[.,]\d{7}', value):
            raise ValueError('Timestamp precision is limited to microseconds')
        value = dt.datetime.fromisoformat(value[:-1] + '+00:00' if value.endswith('Z') else value)
    if isinstance(value, dt.datetime):
        if value.utcoffset() is None:
            raise ValueError('A timestamp needs an explicit timezone')
        delta = value.astimezone(dt.timezone.utc) - EPOCH
        value = (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
    return integer(value)


def kind_name(kind):
    if kind == 'date':
        return 'timestamp'
    if not isinstance(kind, str) or kind not in KINDS:
        raise ValueError('Expected int64, float64 or timestamp')
    return kind


def schema(fields):
    if not isinstance(fields, Mapping) or len(fields) > 32:
        raise ValueError('ordered_fields must map at most 32 field names to types')
    if any(not isinstance(k, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_-]*', k) for k in fields):
        raise ValueError('Invalid ordered metadata field')
    return {name: kind_name(kind) for name, kind in fields.items()}


def scalar(value, kind):
    kind = kind_name(kind)
    if kind == 'timestamp':
        return timestamp_us(value)
    if kind == 'int64':
        return integer(value)
    if _boolean(value) or value is None or isinstance(value, (str, bytes)):
        raise TypeError('Expected a finite float64 number')
    try:
        whole = operator.index(value)
    except TypeError:
        whole = None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError('Expected a finite float64 number') from None
    if not math.isfinite(number):
        raise ValueError('Non-finite float64 values are not supported')
    if whole is not None and int(number) != whole:
        raise ValueError('Integer is not exactly representable as float64')
    return 0.0 if number == 0 else number


def key(value, kind):
    kind = kind_name(kind)
    value = scalar(value, kind)
    if kind == 'float64':
        bits = struct.unpack('>Q', struct.pack('>d', value))[0]
        sortable = (~bits & MASK64) if bits & SIGN64 else bits ^ SIGN64
    else:
        sortable = (value & MASK64) ^ SIGN64
    return sortable.to_bytes(8, 'big')


def bounds(condition, kind):
    """Return exact lower/upper keys and inclusivity; conflicts remain empty."""
    if not isinstance(condition, Mapping):
        condition = {'eq': condition}
    low = high = None
    low_inclusive = high_inclusive = False

    def lower(value, inclusive):
        nonlocal low, low_inclusive
        value = key(value, kind)
        if low is None or value > low:
            low, low_inclusive = value, inclusive
        elif value == low:
            low_inclusive = low_inclusive and inclusive

    def upper(value, inclusive):
        nonlocal high, high_inclusive
        value = key(value, kind)
        if high is None or value < high:
            high, high_inclusive = value, inclusive
        elif value == high:
            high_inclusive = high_inclusive and inclusive

    for op, value in condition.items():
        op = ALIASES.get(op, op)
        if op in ('gt', 'gte'):
            lower(value, op == 'gte')
        elif op in ('lt', 'lte'):
            upper(value, op == 'lte')
        elif op == 'eq':
            lower(value, True)
            upper(value, True)
        elif op == 'range':
            if not isinstance(value, (list, tuple)) or len(value) != 2:
                raise ValueError('range requires [lower, upper]')
            lower(value[0], True)
            upper(value[1], True)
        else:
            raise ValueError('Unsupported ordered operator: ' + str(op))
    return low, low_inclusive, high, high_inclusive


def sql_clause(field, kind, condition, *, enumerate_ids=False):
    """Candidate predicate or ID stream, with identical exact bound semantics."""
    low, li, high, hi = bounds(condition, kind)
    sql = ('SELECT ov.doc_id FROM ordered_values AS ov WHERE ov.field=?'
           if enumerate_ids else
           'EXISTS (SELECT 1 FROM ordered_values AS ov '
           'WHERE ov.doc_id=postings.rowid AND ov.field=?')
    params = [field]
    if low is not None:
        sql += ' AND ov.key' + ('>=' if li else '>') + '?'
        params.append(low)
    if high is not None:
        sql += ' AND ov.key' + ('<=' if hi else '<') + '?'
        params.append(high)
    return sql + ('' if enumerate_ids else ')'), params
