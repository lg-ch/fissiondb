"""Exact ordered predicates for the immutable cascade adapter.

Dates are signed UTC microseconds since Unix epoch. The public live collection
API is separate; this module binds the installed static `sc_query_where` ABI.
"""
import ctypes as C
import datetime as dt
import math
import operator
import re
import struct
from collections.abc import Mapping

I64, F64, TIMESTAMP = 1, 2, 3
LOWER, UPPER, LOWER_INCLUSIVE, UPPER_INCLUSIVE = 1, 2, 4, 8
KINDS = {'int64': I64, 'float64': F64, 'timestamp': TIMESTAMP, 'date': TIMESTAMP}
ALIASES = {'<': 'lt', '<=': 'lte', '>': 'gt', '>=': 'gte', '==': 'eq'}
EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)


class RangePredicate(C.Structure):
    _fields_ = [('column', C.c_void_p), ('lower', C.c_uint64), ('upper', C.c_uint64),
                ('flags', C.c_uint32), ('reserved', C.c_uint32)]


def is_boolean(value):
    # Also reject numpy booleans without making this scalar parser import NumPy.
    return isinstance(value, bool) or getattr(getattr(value, 'dtype', None), 'kind', None) == 'b'


def kind_id(kind):
    if is_boolean(kind):
        raise TypeError('A boolean is not a field type')
    if isinstance(kind, str):
        try:
            return KINDS[kind]
        except KeyError:
            raise ValueError('Expected int64, float64 or timestamp') from None
    try:
        kind = operator.index(kind)
    except TypeError:
        raise TypeError('Expected an ordered field type') from None
    if kind not in (I64, F64, TIMESTAMP):
        raise ValueError('Unsupported ordered field type')
    return int(kind)


def integer(value):
    if is_boolean(value):
        raise TypeError('A boolean is not an ordered number')
    try:
        value = operator.index(value)
    except TypeError:
        raise TypeError('Expected a signed int64 value, without float conversion') from None
    if not -(1 << 63) <= value < (1 << 63):
        raise ValueError('Value is outside signed int64')
    return value


def timestamp_us(value):
    """Convert an explicit instant using integer arithmetic, including pre-epoch."""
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


def scalar(value, kind):
    kind = kind_id(kind)
    if kind == TIMESTAMP:
        return timestamp_us(value)
    if kind == I64:
        return integer(value)
    if is_boolean(value) or value is None or isinstance(value, (str, bytes)):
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
        raise ValueError('Non-finite float64 bounds are not supported')
    if whole is not None and int(number) != whole:
        raise ValueError('Integer is not exactly representable as float64')
    return 0.0 if number == 0 else number


def bound_bits(value, kind):
    kind = kind_id(kind)
    number = scalar(value, kind)
    if kind == F64:
        return struct.unpack('<Q', struct.pack('<d', number))[0]
    return number & ((1 << 64) - 1)


def predicate(column, kind, condition):
    """AND all bounds; range is inclusive. Reversed intervals stay empty.

    An empty dictionary matches any present value. None is not a numeric bound;
    omit a bound to leave that side open. Unknown operators are errors.
    """
    kind = kind_id(kind)
    if not isinstance(condition, Mapping):
        condition = {'eq': condition}
    low = high = None
    low_inclusive = high_inclusive = False

    def lower(value, inclusive):
        nonlocal low, low_inclusive
        value = scalar(value, kind)
        if low is None or value > low:
            low, low_inclusive = value, inclusive
        elif value == low:
            low_inclusive = low_inclusive and inclusive

    def upper(value, inclusive):
        nonlocal high, high_inclusive
        value = scalar(value, kind)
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
            lower(value, True); upper(value, True)
        elif op == 'range':
            if not isinstance(value, (list, tuple)) or len(value) != 2:
                raise ValueError('range requires [lower, upper]')
            lower(value[0], True); upper(value[1], True)
        else:
            raise ValueError('Unsupported ordered operator: ' + str(op))
    flags = ((LOWER | (LOWER_INCLUSIVE if low_inclusive else 0)) if low is not None else 0)
    flags |= ((UPPER | (UPPER_INCLUSIVE if high_inclusive else 0)) if high is not None else 0)
    return RangePredicate(column, bound_bits(low, kind) if low is not None else 0,
                          bound_bits(high, kind) if high is not None else 0, flags, 0)


def bind(path, bits=256):
    from pathlib import Path
    from ._cascade_abi import bind as category_bind, CategoryStats
    from ._cascade_abi import Stats
    lib = category_bind(Path(path), bits)
    if hasattr(lib, 'sc_input_dim'):
        lib.sc_input_dim.argtypes = [C.c_void_p]
        lib.sc_input_dim.restype = C.c_uint32
        lib.sc_transform_dim.argtypes = [C.c_void_p]
        lib.sc_transform_dim.restype = C.c_uint32
        lib.sc_total_bits.argtypes = []
        lib.sc_total_bits.restype = C.c_uint32
    if hasattr(lib, 'sc_normalize_vector_f16_dim'):
        lib.sc_normalize_vector_f16_dim.argtypes = [C.c_void_p, C.c_void_p, C.c_uint32]
        lib.sc_normalize_vector_f16_dim.restype = C.c_int
        lib.sc_score_f16_batch_dim.argtypes = [C.c_void_p, C.c_void_p, C.c_uint32, C.c_void_p, C.c_uint32]
        lib.sc_score_f16_batch_dim.restype = C.c_int
    if hasattr(lib, 'sc_fork'):
        lib.sc_fork.argtypes = [C.c_void_p]
        lib.sc_fork.restype = C.c_void_p
        lib.sc_session_memory.argtypes = [C.c_void_p, C.POINTER(C.c_uint64)]
        lib.sc_session_memory.restype = C.c_int
    lib.sc_range_build.argtypes = [C.c_void_p, C.c_char_p, C.c_char_p, C.c_char_p, C.c_uint32]
    lib.sc_range_build.restype = C.c_int
    lib.sc_range_open.argtypes = [C.c_void_p, C.c_char_p]
    lib.sc_range_open.restype = C.c_void_p
    lib.sc_range_close.argtypes = [C.c_void_p]
    lib.sc_range_close.restype = None
    lib.sc_range_info.argtypes = [C.c_void_p, C.POINTER(C.c_uint64)]
    lib.sc_range_info.restype = C.c_int
    lib.sc_query_where.argtypes = [C.c_void_p, C.c_void_p] + [C.c_uint32] * 3 + [
        C.POINTER(C.c_void_p), C.POINTER(C.c_uint32), C.POINTER(C.c_uint32), C.c_uint32,
        C.POINTER(RangePredicate), C.c_uint32, C.c_void_p, C.c_void_p,
        C.POINTER(Stats), C.POINTER(CategoryStats), C.c_void_p]
    lib.sc_query_where.restype = C.c_int
    # Old frozen libraries remain usable for the original top-10 API.
    if hasattr(lib, 'sc_query_where_k'):
        lib.sc_query_where_k.argtypes = lib.sc_query_where.argtypes[:5] + [C.c_uint32] + lib.sc_query_where.argtypes[5:]
        lib.sc_query_where_k.restype = C.c_int
    if hasattr(lib, 'sc_query_where_masked_k'):
        lib.sc_query_where_masked_k.argtypes = lib.sc_query_where_k.argtypes + [C.POINTER(C.c_uint64), C.c_uint32]
        lib.sc_query_where_masked_k.restype = C.c_int
    if hasattr(lib, 'sc_assignment_cell'):
        lib.sc_assignment_cell.argtypes = [C.c_void_p, C.c_uint32, C.POINTER(C.c_uint32), C.c_uint32]
        lib.sc_assignment_cell.restype = C.c_int
    if hasattr(lib, 'sc_normalize_vector_f16'):
        lib.sc_normalize_vector_f16.argtypes = [C.c_void_p, C.c_void_p]
        lib.sc_normalize_vector_f16.restype = C.c_int
        lib.sc_score_f16_batch.argtypes = [C.c_void_p, C.c_void_p, C.c_uint32, C.c_void_p]
        lib.sc_score_f16_batch.restype = C.c_int
    if hasattr(lib, 'sc_query_k'):
        lib.sc_query_k.argtypes = [C.c_void_p, C.c_void_p] + [C.c_uint32] * 4 + [
            C.c_void_p, C.c_void_p, C.POINTER(Stats)]
        lib.sc_query_k.restype = C.c_int
    return lib


def search_where(lib, index, query, fields, where, *, pages=None, probes=3072, pool=4000, rerank=400, top_k=10,
                 excl_assignments=None):
    """Search with {name: (column_handle, type)} and an AND `where` dictionary.

    Type 'category' accepts an integer, a list, {'eq': code}, or {'in': codes}.
    Ordered types accept predicate()'s operators. Handles belong to this index.
    top_k may be any value in 1..rerank. Wider result windows do not increase
    the candidate pool or rerank reads; their retrieval recall must be measured.
    excl_assignments is a strictly increasing uint64 sequence of (cell<<32)|slot,
    at most 32 MiB; native validation rejects nonexistent or duplicate slots.
    """
    import numpy as np
    from ._cascade_abi import CategoryStats
    from ._cascade_abi import Stats
    if not isinstance(where, Mapping) or len(where) > 8:
        raise ValueError('where must contain at most eight fields combined by AND')
    probes, pool, rerank, top_k = map(integer, (probes, pool, rerank, top_k))
    if not 1 <= probes <= 0xFFFFFFFF or not 10 <= rerank <= 1000000 or not 2 * rerank <= pool <= 10000000 or not 1 <= top_k <= rerank:
        raise ValueError('Invalid probe, candidate-pool or rerank budget')
    if top_k != 10 and not hasattr(lib, 'sc_query_where_k'):
        raise ValueError('This static library only supports top_k=10')
    query = np.ascontiguousarray(query, dtype=np.float32)
    dimension = int(lib.sc_input_dim(index)) if hasattr(lib, 'sc_input_dim') else 1024
    if not 1 <= dimension <= 1024 or query.ndim != 1 or len(query) != dimension or not np.isfinite(query).all():
        raise ValueError(f'This cascade requires a finite {dimension}-dimensional query')
    excluded = None
    if excl_assignments is not None:
        if not hasattr(excl_assignments, '__len__') or len(excl_assignments) > 4_194_304:
            raise ValueError('Assignment exclusions require a bounded sequence of at most 32 MiB')
        if len(excl_assignments):
            raw = np.asarray(excl_assignments)
            if raw.ndim != 1 or raw.dtype.kind not in 'iu' or (raw.dtype.kind == 'i' and raw.min() < 0):
                raise ValueError('Assignment exclusions require nonnegative uint64 integers')
            if not hasattr(lib, 'sc_query_where_masked_k'):
                raise ValueError('This static library does not support assignment exclusions')
            excluded = np.ascontiguousarray(raw, dtype=np.uint64)
    categories, values, lengths, ranges = [], [], [], []
    for name, condition in where.items():
        if name not in fields:
            raise ValueError('Unknown metadata field: ' + str(name))
        column, kind = fields[name]
        details = (C.c_uint64 * 6)()
        if kind != 'category':
            if lib.sc_range_info(column, details) or int(details[2]) != kind_id(kind):
                raise ValueError('Ordered column handle/type mismatch: ' + str(name))
            ranges.append(predicate(column, kind, condition))
            continue
        if lib.sc_category_info(column, details):
            raise ValueError('Category column handle/type mismatch: ' + str(name))
        if isinstance(condition, Mapping):
            if set(condition) == {'eq'}:
                codes = [condition['eq']]
            elif set(condition) == {'in'}:
                codes = condition['in']
                if not isinstance(codes, (list, tuple)):
                    raise ValueError('Category in requires a list')
            else:
                raise ValueError('Category fields support eq and in')
        else:
            codes = condition if isinstance(condition, (list, tuple)) else [condition]
        codes = [integer(value) for value in codes]
        if any(value < 0 or value > 0xFFFFFFFF for value in codes):
            raise ValueError('Category codes must fit uint32')
        categories.append(column); values.extend(codes); lengths.append(len(codes))
    if len(values) > 65536:
        raise ValueError('Too many category values')
    cp = (C.c_void_p * len(categories))(*categories)
    cv = (C.c_uint32 * len(values))(*values)
    cl = (C.c_uint32 * len(lengths))(*lengths)
    rp = (RangePredicate * len(ranges))(*ranges)
    ids, scores = np.empty(top_k, 'u4'), np.empty(top_k, 'f4')
    stats, metadata = Stats(), CategoryStats()
    prefix = (index, query.ctypes.data, probes, pool, rerank)
    search = lib.sc_query_where
    if excluded is not None:
        search = lib.sc_query_where_masked_k
        prefix += (top_k,)
    elif top_k != 10:
        search = lib.sc_query_where_k
        prefix += (top_k,)
    tail = (() if excluded is None else (excluded.ctypes.data_as(C.POINTER(C.c_uint64)), len(excluded)))
    n = search(*prefix,
        cp, cv, cl, len(categories), rp, len(ranges), ids.ctypes.data, scores.ctypes.data,
        C.byref(stats), C.byref(metadata), pages, *tail)
    if n < 0:
        raise OSError('Static filtered search failed: ' + str(n))
    return ids[:n], scores[:n], stats, metadata
