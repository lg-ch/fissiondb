"""Public range bound/date parsing: exact scalar values, no vector IO."""
import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path
import struct

import pytest

SPEC = importlib.util.spec_from_file_location('range_api_under_test', Path(__file__).with_name('range_api.py'))
API = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(API)
I64, F64, DATE = 1, 2, 3
MASK = 2**64 - 1


def fbits(value):
    return struct.unpack('<Q', struct.pack('<d', value))[0]


@pytest.mark.parametrize('value', [-(2**63), -(2**63) + 1, -(2**53) - 1, -1, 0,
                                 2**53 - 1, 2**53, 2**53 + 1, 2**63 - 1])
def test_integer_bounds_preserve_every_bit(value):
    assert API.bound_bits(value, I64) == value & MASK


@pytest.mark.parametrize('value', [-(2**63) - 1, 2**63, 1.0, 2**53 + 0.0, '123'])
def test_integer_bounds_reject_overflow_and_lossy_types(value):
    with pytest.raises((TypeError, ValueError, OverflowError)):
        API.bound_bits(value, I64)


@pytest.mark.parametrize('value', [0.0, -0.0, float.fromhex('0x0.0000000000001p-1022'),
                                 -float.fromhex('0x0.0000000000001p-1022'),
                                 float.fromhex('0x1.fffffffffffffp+1023'), 2**54])
def test_float_bounds_are_exact_and_signed_zero_is_canonical(value):
    assert API.bound_bits(value, F64) == (0 if value == 0 else fbits(float(value)))


@pytest.mark.parametrize('value', [float('nan'), float('inf'), -float('inf'), 2**53 + 1])
def test_nonfinite_or_inexact_integer_float_bound_rejected(value):
    with pytest.raises((TypeError, ValueError, OverflowError)):
        API.bound_bits(value, F64)


@pytest.mark.parametrize('stamp,expected', [
    ('1970-01-01T00:00:00Z', 0),
    ('1970-01-01T01:00:00+01:00', 0),
    ('1969-12-31T23:59:59.999999Z', -1),
    ('1970-01-01T00:00:00.000001Z', 1),
    ('2026-03-29T01:30:00+01:00', 1774744200000000),
    ('2026-03-29T02:30:00+02:00', 1774744200000000),
])
def test_dates_normalize_explicit_offsets_exactly(stamp, expected):
    assert API.timestamp_us(stamp) == expected
    assert API.bound_bits(stamp, DATE) == expected & MASK


def test_datetime_and_far_future_do_not_round_through_float():
    instant = datetime(2256, 1, 1, 0, 0, 0, 123457, tzinfo=timezone.utc)
    delta = instant - datetime(1970, 1, 1, tzinfo=timezone.utc)
    expected = (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
    assert expected > 2**53
    assert API.timestamp_us(instant) == expected
    assert API.timestamp_us(instant.isoformat()) == expected
    assert API.timestamp_us(instant.astimezone(timezone(timedelta(hours=-7)))) == expected
    for value in (-(2**63), 2**63 - 1):
        assert API.timestamp_us(value) == value


@pytest.mark.parametrize('value', [
    '2026-01-01', '2026-01-01T00:00:00', datetime(2026, 1, 1),
    '2026-01-01T00:00:00.1234567Z', '2026-01-01T00:00:60Z',
    'not-a-date', 1.5, -(2**63) - 1, 2**63,
])
def test_dates_reject_naive_invalid_overprecision_and_overflow(value):
    with pytest.raises((TypeError, ValueError, OverflowError)):
        API.timestamp_us(value)


@pytest.mark.parametrize('condition,lower,upper,flags', [
    ({}, 0, 0, 0),
    ({'gte': -3}, -3, 0, 5),
    ({'lt': 8}, 0, 8, 2),
    ({'range': [-3, 8]}, -3, 8, 15),
    ({'eq': 7}, 7, 7, 15),
    ({'gt': 5, 'gte': 5, 'lt': 8, 'lte': 8}, 5, 8, 3),
    ({'gt': -8, 'gte': -3, 'lt': 9, 'lte': 8}, -3, 8, 15),
    ({'eq': 7, 'gt': 7}, 7, 7, 11),
    ({'gte': 9, 'lte': 8}, 9, 8, 15),
])
def test_predicate_tightens_bounds_and_retains_exclusivity(condition, lower, upper, flags):
    result = API.predicate(123, I64, condition)
    assert result.column == 123
    assert result.lower == lower & MASK
    assert result.upper == upper & MASK
    assert result.flags == flags
    assert result.reserved == 0


@pytest.mark.parametrize('condition', [{'bad': 1}, {'range': [1]}, {'range': [1, 2, 3]},
                                        {'gte': float('nan')}, {'eq': 2**63}])
def test_invalid_predicates_rejected(condition):
    with pytest.raises((TypeError, ValueError, OverflowError)):
        API.predicate(123, I64, condition)


@pytest.mark.parametrize('kind', [I64, F64, DATE])
@pytest.mark.parametrize('value', [True, False, None])
def test_bool_and_none_are_not_range_bounds(kind, value):
    with pytest.raises((TypeError, ValueError, OverflowError)):
        API.bound_bits(value, kind)
    with pytest.raises((TypeError, ValueError, OverflowError)):
        API.predicate(123, kind, {'gte': value})


@pytest.mark.parametrize('condition,canonical', [
    ({'>': -5, '<=': 3}, {'gt': -5, 'lte': 3}),
    ({'==': 2**53+1}, {'eq': 2**53+1}),
    ({'>=': 0, '<': 1}, {'gte': 0, 'lt': 1}),
])
def test_operator_aliases_retain_exact_bounds(condition, canonical):
    actual, expected = API.predicate(123, I64, condition), API.predicate(123, I64, canonical)
    assert bytes(actual) == bytes(expected)


@pytest.mark.parametrize('kind', [I64, F64, DATE])
@pytest.mark.parametrize('value', [True, False])
def test_numpy_boolean_is_never_an_ordered_number(kind, value):
    import numpy as np
    scalar = np.bool_(value)
    with pytest.raises((TypeError, ValueError, OverflowError)):
        API.bound_bits(scalar, kind)
    with pytest.raises((TypeError, ValueError, OverflowError)):
        API.predicate(123, kind, {'eq': scalar})
