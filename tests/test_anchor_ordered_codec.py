"""Exact native ordered tags, checked against scalar predicates and key ranges."""
import datetime as dt
import math
from pathlib import Path
import random
import struct
import sys
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from fissiondb import _anchor_ordered as codec
from fissiondb import _ordered_meta as ordered


MIN64, MAX64 = -(1 << 63), (1 << 63) - 1


def matches(metadata, where, fields):
    document = set(codec.encode(metadata, fields))
    keys, groups = codec.compile(where, fields)
    offset = 0
    for count in groups:
        assert count > 0
        if not any(key in document for key in keys[offset:offset + count]):
            return False
        offset += count
    assert offset == len(keys)
    return True


def test_schema_namespace_fixed_width_and_decoding():
    fields = {'n': 'int64', 'when': 'date', 'x': 'float64'}
    assert codec.schema(fields) == {'n': 'int64', 'when': 'timestamp', 'x': 'float64'}
    values = {'n': -(1 << 53) - 1, 'when': '1969-12-31T23:59:59.999999Z', 'x': -0.5,
              'category': 'news'}
    tags = codec.encode(values, fields)
    assert len(tags) == 51 and len(set(tags)) == 51
    assert all(t.startswith('#ord:') and 'category' not in t for t in tags)
    for field, kind in codec.schema(fields).items():
        relevant = [t for t in tags if t.startswith(f'#ord:{field}:{kind}:')]
        assert [int(t.split(':')[3]) for t in relevant] == list(range(0, 65, 4))
        assert [len(t.split(':')[4]) for t in relevant] == list(range(17))
    assert codec.decode_tags(tags + ['category:news'] + tags, fields) == {
        'n': -(1 << 53) - 1, 'when': -1, 'x': -0.5}
    assert codec.encode({'legacy': None}, fields) == []
    assert codec.decode_tags(codec.encode({'other': 3}, {'other': 'int64'}), fields) == {}
    assert codec.compile({'legacy': object()}, fields) == ([], [])
    assert codec.compile(None, fields) == ([], [])


@pytest.mark.parametrize('bad', [{'#ord:x': 'int64'}, {'x': 'str'}, {'x': None},
                               {'x': 'int64', 'n\x01': 'float64'},
                               {'a' * 255: 'timestamp'}, [], {f'f{i}': 'int64' for i in range(33)}])
def test_schema_rejects_invalid_or_unrepresentable_tags(bad):
    with pytest.raises((ValueError, TypeError)):
        codec.schema(bad)


def test_signed_extremes_strict_bounds_and_reversed_ranges():
    fields = {'n': 'int64'}
    values = [MIN64, MIN64 + 1, -(1 << 53) - 1, -1, 0, 1, (1 << 53) + 1, MAX64 - 1, MAX64]
    cases = [({'lt': MIN64}, []), ({'gt': MAX64}, []),
             ({'gte': MIN64, 'lte': MAX64}, values),
             ({'gt': MIN64, 'lt': MAX64}, values[1:-1]),
             ({'gte': 0, '<': 2}, [0, 1]),
             ({'==': (1 << 53) + 1}, [(1 << 53) + 1]),
             ({'gt': 0, 'lte': 0}, []), ({'range': [1, -1]}, []),
             (('range', 1, -1), []), (('range', -1, 1), [-1, 0, 1])]
    for condition, expected in cases:
        assert [v for v in values if matches({'n': v}, {'n': condition}, fields)] == expected
        assert not matches({}, {'n': condition}, fields)
    for condition in ({'gt': MAX64}, {'lt': MIN64}, []):
        keys, groups = codec.compile({'n': condition}, fields)
        assert groups == [1] and '\x01' in keys[0]


def test_in_missingness_and_multiple_fields():
    fields = {'n': 'int64', 'x': 'float64'}
    documents = [{}, {'n': 0}, {'n': 1}, {'n': 2, 'x': 0.0}, {'n': 2, 'x': 1.0}]
    for condition in ({}, {'exists': True}, ('exists',)):
        assert [i for i, d in enumerate(documents) if matches(d, {'n': condition}, fields)] == [1, 2, 3, 4]
    for condition in ([0, 2], (0, 2), {'in': [0, 2, 2]}):
        assert [i for i, d in enumerate(documents) if matches(d, {'n': condition}, fields)] == [1, 3, 4]
    assert [i for i, d in enumerate(documents)
            if matches(d, {'n': [0, 2], 'x': {'lt': 1}}, fields)] == [3]
    assert not any(matches(d, {'n': {'in': []}}, fields) for d in documents)
    keys, groups = codec.compile({'n': {'in': [2, 2]}}, fields)
    assert groups == [1] and len(keys) == 1
    assert matches({'n': 255}, {'n': list(range(256))}, fields)


def test_float_exact_values_and_signed_zero():
    fields = {'x': 'float64'}
    tiny = math.ulp(0.0)
    values = [-sys.float_info.max, -1.0, -tiny, -0.0, 0.0, tiny, 1.0, sys.float_info.max]
    for op, expected in [('lt', values[:3]), ('eq', values[3:5]), ('gt', values[5:])]:
        assert [v for v in values if matches({'x': v}, {'x': {op: 0.0}}, fields)] == expected
    assert codec.encode({'x': -0.0}, fields) == codec.encode({'x': 0.0}, fields)
    for value in values:
        decoded = codec.decode_tags(codec.encode({'x': value}, fields), fields)['x']
        assert decoded == value
        if value == 0:
            assert math.copysign(1, decoded) == 1
    assert matches({'x': tiny}, {'x': {'gt': 0, 'lt': 1}}, fields)
    assert not matches({'x': sys.float_info.max}, {'x': {'gt': sys.float_info.max}}, fields)
    assert not matches({'x': -sys.float_info.max}, {'x': {'lt': -sys.float_info.max}}, fields)


def test_timestamp_offsets_dst_folds_and_microseconds():
    fields = {'t': 'timestamp'}
    paris = ZoneInfo('Europe/Paris')
    first = dt.datetime(2026, 10, 25, 2, 30, 0, 123456, tzinfo=paris, fold=0)
    second = first.replace(fold=1)
    assert ordered.timestamp_us(second) - ordered.timestamp_us(first) == 3_600_000_000
    assert matches({'t': first}, {'t': '2026-10-25T00:30:00.123456Z'}, fields)
    assert not matches({'t': second}, {'t': first}, fields)
    assert matches({'t': second}, {'t': {'gt': first, 'lte': second}}, fields)
    assert matches({'t': first}, {'t': {'in': [first.isoformat()]}}, fields)
    assert matches({'t': -1}, {'t': '1969-12-31T23:59:59.999999Z'}, fields)
    assert not matches({'t': 0}, {'t': {'lt': '1970-01-01T00:00:00Z'}}, fields)
    assert matches({'t': 1}, {'t': {'gt': 0, 'lt': 2}}, fields)
    for value in (MIN64, MAX64, first, second):
        assert codec.decode_tags(codec.encode({'t': value}, fields), fields)['t'] == ordered.timestamp_us(value)


@pytest.mark.parametrize('kind,value', [
    ('int64', True), ('int64', None), ('int64', 1.0), ('int64', MIN64 - 1), ('int64', MAX64 + 1),
    ('int64', []), ('int64', {}), ('float64', None), ('float64', True),
    ('float64', '1'), ('float64', math.nan), ('float64', math.inf), ('float64', -math.inf),
    ('float64', (1 << 53) + 1), ('timestamp', None), ('timestamp', True), ('timestamp', 1.0),
    ('timestamp', dt.datetime(2026, 1, 1)), ('timestamp', '2026-01-01T00:00:00'),
    ('timestamp', '2026-01-01T00:00:00.1234567Z'),
])
def test_invalid_scalars_rejected_for_writes_equality_and_in(kind, value):
    fields = {'f': kind}
    for call in (lambda: codec.encode({'f': value}, fields),
                 lambda: codec.compile({'f': {'eq': value}}, fields),
                 lambda: codec.compile({'f': {'in': [value]}}, fields)):
        with pytest.raises((ValueError, TypeError)):
            call()


@pytest.mark.parametrize('condition', [
    {'exists': False}, {'exists': 1}, {'exists': None}, {'exists': True, 'gte': 0},
    {'in': [1], 'gt': 0}, {'in': 1}, {'in': list(range(257))},
    {'gte': 0, '>=': 1}, {'eq': 0, '==': 0}, {'re': '.*'}, {'range': [1]},
    {'range': [1, 2, 3]}, {'range': [None, 1]}, ('range', 1), ('exists', True),
])
def test_invalid_conditions_rejected(condition):
    with pytest.raises((ValueError, TypeError)):
        codec.compile({'n': condition}, {'n': 'int64'})


def test_decode_rejects_corruption():
    fields = {'n': 'int64', 'x': 'float64'}
    with pytest.raises(ValueError, match='Conflicting'):
        codec.decode_tags(codec.encode({'n': 0}, fields) + codec.encode({'n': 1}, fields), fields)
    for tag in ('#ord:n:float64:64:8000000000000000', '#ord:n:int64:64:xyz',
                '#ord:n:int64:64:FFFFFFFFFFFFFFFF', '#ord:n:int64:64:1',
                '#ord:x:float64:64:7fffffffffffffff',  # Noncanonical negative zero.
                '#ord:x:float64:64:fff0000000000000',  # Positive infinity.
                '#ord:x:float64:64:fff8000000000000'):  # NaN.
        with pytest.raises(ValueError):
            codec.decode_tags([tag], fields)


def test_radix_cover_is_disjoint_complete_and_bounded():
    rng = random.Random(511)
    intervals = [(0, (1 << 64) - 1), (1, (1 << 64) - 2), (0, 0), ((1 << 64) - 1, (1 << 64) - 1)]
    intervals.extend(sorted((rng.getrandbits(64), rng.getrandbits(64))) for _ in range(3000))
    for low, high in intervals:
        blocks = list(codec._cover(low, high))
        assert 1 <= len(blocks) <= 464
        next_start = low
        for bits, prefix in blocks:
            assert bits in range(0, 65, 4)
            start = prefix << (64 - bits)
            end = start + (1 << (64 - bits)) - 1
            assert start == next_start and end <= high
            next_start = end + 1
        assert next_start == high + 1


@pytest.mark.parametrize('kind', ['int64', 'float64', 'timestamp'])
def test_random_predicates_match_brute_ordered_key_ranges(kind):
    rng = random.Random(173)
    if kind == 'float64':
        values = [struct.unpack('>d', rng.getrandbits(64).to_bytes(8, 'big'))[0] for _ in range(150)]
        values = [v for v in values if math.isfinite(v)] + [-0.0, 0.0, math.ulp(0.0)]
    else:
        values = [rng.randrange(MIN64, MAX64 + 1) for _ in range(150)] + [MIN64, MAX64, -1, 0, 1]
    fields = {'v': kind}
    documents = [(set(codec.encode({'v': v}, fields)), ordered.key(v, kind)) for v in values]
    for _ in range(150):
        a, b = rng.choice(values), rng.choice(values)
        lower_op, upper_op = rng.choice(['gt', 'gte']), rng.choice(['lt', 'lte'])
        keys, counts = codec.compile({'v': {lower_op: a, upper_op: b}}, fields)
        assert len(counts) == 1
        key_set = set(keys)
        ka, kb = ordered.key(a, kind), ordered.key(b, kind)
        for tags, kv in documents:
            expected = (kv > ka or (lower_op == 'gte' and kv == ka)) and (
                kv < kb or (upper_op == 'lte' and kv == kb))
            assert bool(tags & key_set) == expected


def test_small_domain_exhaustive_open_and_closed_intervals():
    fields = {'n': 'int64'}
    documents = [(n, set(codec.encode({'n': n}, fields))) for n in range(-19, 20)]
    for low in range(-17, 18):
        for high in range(-17, 18):
            for li in (False, True):
                for hi in (False, True):
                    where = {'n': {'gte' if li else 'gt': low, 'lte' if hi else 'lt': high}}
                    keys, _ = codec.compile(where, fields)
                    keys = set(keys)
                    found = [n for n, tags in documents if tags & keys]
                    expected = [n for n, _ in documents if (n >= low if li else n > low)
                                and (n <= high if hi else n < high)]
                    assert found == expected
