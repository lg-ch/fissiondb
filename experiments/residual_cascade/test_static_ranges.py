"""Exact i64/f64/date range pushdown on disposable frozen cascade fixtures.

Scalar eligibility is evaluated independently with Python int/float comparisons;
no scalar truth is inferred from native cell summaries or decoded range masks.
"""
import ctypes as C
import importlib.util
import os
from pathlib import Path
import shutil
import struct

import numpy as np
import pytest

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location('static_range_fixture', HERE / 'test_static_categories.py')
CAT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CAT)
BASE = CAT.BASE
libraries, source, built = BASE.libraries, BASE.source, BASE.built
I64, F64, DATE = 1, 2, 3
MASK = 2**64 - 1


class RangePredicate(C.Structure):
    _fields_ = [('column', C.c_void_p), ('lower', C.c_uint64), ('upper', C.c_uint64),
                ('flags', C.c_uint32), ('reserved', C.c_uint32)]


def bits(value, kind):
    return (struct.unpack('<Q', struct.pack('<d', float(value)))[0]
            if kind == F64 else int(value) & MASK)


def pred(column, kind, lower=None, upper=None, low_inclusive=True, high_inclusive=True):
    flags = (1 | (4 if low_inclusive else 0)) if lower is not None else 0
    flags |= (2 | (8 if high_inclusive else 0)) if upper is not None else 0
    return RangePredicate(column, 0 if lower is None else bits(lower, kind),
                          0 if upper is None else bits(upper, kind), flags, 0)


def bind(lib):
    CAT.category_bind(lib)
    lib.sc_range_build.argtypes = [C.c_void_p, C.c_char_p, C.c_char_p, C.c_char_p, C.c_uint32]
    lib.sc_range_build.restype = C.c_int
    lib.sc_range_open.argtypes = [C.c_void_p, C.c_char_p]
    lib.sc_range_open.restype = C.c_void_p
    lib.sc_range_close.argtypes = [C.c_void_p]
    lib.sc_range_close.restype = None
    lib.sc_range_info.argtypes = [C.c_void_p, C.POINTER(C.c_uint64)]
    lib.sc_range_info.restype = C.c_int
    lib.sc_prefix_pages_build.argtypes = [C.c_void_p, C.c_char_p]
    lib.sc_prefix_pages_build.restype = C.c_int
    lib.sc_prefix_pages_open.argtypes = [C.c_void_p, C.c_char_p]
    lib.sc_prefix_pages_open.restype = C.c_void_p
    lib.sc_prefix_pages_close.argtypes = [C.c_void_p]
    lib.sc_query_where.argtypes = (
        [C.c_void_p, C.c_void_p] + [C.c_uint32] * 3 +
        [C.POINTER(C.c_void_p), C.POINTER(C.c_uint32), C.POINTER(C.c_uint32), C.c_uint32,
         C.POINTER(RangePredicate), C.c_uint32, C.c_void_p, C.c_void_p,
         C.POINTER(BASE.RUN.Stats), C.POINTER(CAT.CategoryStats), C.c_void_p])
    lib.sc_query_where.restype = C.c_int
    return lib


def query(lib, index, vector, predicates, *, columns=(), categories=(), pages=None,
          probes=9, pool=8192, rr=1536):
    cols = (C.c_void_p * len(columns))(*columns)
    flat = [v for values in categories for v in values]
    vals = (C.c_uint32 * len(flat))(*flat)
    lens = (C.c_uint32 * len(categories))(*(len(v) for v in categories))
    ranges = (RangePredicate * len(predicates))(*predicates)
    ids, scores = np.full(10, CAT.MISSING, 'u4'), np.full(10, np.nan, 'f4')
    stats, metadata = BASE.RUN.Stats(), CAT.CategoryStats()
    n = lib.sc_query_where(index, vector.ctypes.data, probes, pool, rr, cols, vals, lens,
        len(columns), ranges, len(predicates), ids.ctypes.data, scores.ctypes.data,
        C.byref(stats), C.byref(metadata), pages)
    return n, ids[:max(0, n)].copy(), scores[:max(0, n)].copy(), stats, metadata


def eligible(column, lower=None, upper=None, low_inclusive=True, high_inclusive=True):
    values, valid, kind = column['values'], column['valid'], column['kind']
    cast = float if kind == F64 else int
    return np.array([bool(present and
        (lower is None or (cast(value) >= lower if low_inclusive else cast(value) > lower)) and
        (upper is None or (cast(value) <= upper if high_inclusive else cast(value) < upper)))
        for value, present in zip(values, valid)], dtype=bool)


def assert_exact(actual, expected):
    assert actual[0] == expected[0] >= 0
    np.testing.assert_array_equal(actual[1], expected[1])
    np.testing.assert_array_equal(actual[2], expected[2])
    for name in ('stage1_scored', 'stage2_scored', 'stage2_reads', 'stage2_bytes', 'rerank_reads', 'rerank_bytes'):
        assert getattr(actual[3], name) == getattr(expected[3], name), name


@pytest.fixture(scope='module')
def range_columns(built, source, tmp_path_factory):
    out, lib, width = built
    bind(lib)
    directory = tmp_path_factory.mktemp(f'static-ranges-{width}')
    n = 1536
    present = np.ones(n, dtype='u1'); present[::17] = 0
    integers = np.arange(n, dtype='<i8') - 768
    integer_edges = [-(2**63), -(2**63)+1, -(2**53)-1, -(2**53), -(2**53)+1,
                     2**53-1, 2**53, 2**53+1, 2**63-2, 2**63-1]
    integers[1:1+len(integer_edges)] = integer_edges
    floats = (np.arange(n, dtype='<f8') - 768) / 7
    tiny = np.nextafter(0.0, 1.0)
    float_edges = [-np.finfo('f8').max, -tiny, -0.0, 0.0, tiny,
                   np.nextafter(1.0, 0.0), 1.0, np.nextafter(1.0, 2.0), np.finfo('f8').max]
    floats[1:1+len(float_edges)] = float_edges
    dates = np.arange(n, dtype='<i8') * 1_000_001 + 9_025_257_600_123_457
    dates[1:5] = [-(2**63), -1, 0, 2**63-1]
    rare = np.zeros(n, dtype='<i8')
    vector = source[4][3]
    raw = np.fromfile(source[3], '<f2', offset=8).reshape(n, 1024).astype('f8')
    rare[np.argsort(raw @ vector.astype('f8'))[:7]] = 777
    definitions = {
        'integer': (integers, present, I64), 'float': (floats, present, F64),
        'date': (dates, present, DATE), 'rare': (rare, np.ones(n, 'u1'), I64),
        'missing': (integers, np.zeros(n, 'u1'), I64),
        'all': (integers, np.ones(n, 'u1'), I64),
    }
    categories = np.arange(n, dtype='u4') % 5
    categories[::19] = CAT.MISSING
    before = BASE.hashes(out), BASE.hashes(source[0])
    index = lib.sc_open(os.fsencode(out), os.fsencode(source[3])); assert index
    result = {}
    try:
        for name, (values, valid, kind) in definitions.items():
            raw_path, valid_path, path = (directory / (name + suffix) for suffix in ('.raw', '.valid', '.range'))
            values.tofile(raw_path); valid.tofile(valid_path)
            assert lib.sc_range_build(index, os.fsencode(raw_path), os.fsencode(valid_path), os.fsencode(path), kind) == 0
            result[name] = dict(values=values, valid=valid, kind=kind, raw=raw_path, validity=valid_path, path=path)
        category_path, category_raw = directory / 'category.bin', directory / 'category.u32'
        categories.tofile(category_raw)
        assert lib.sc_category_build(index, os.fsencode(category_raw), os.fsencode(category_path), 5) == 0
        pages = directory / 'prefix-pages.bin'
        assert lib.sc_prefix_pages_build(index, os.fsencode(pages)) == 0
    finally:
        lib.sc_close(index)
    assert (BASE.hashes(out), BASE.hashes(source[0])) == before
    return result, category_path, categories, pages


@pytest.fixture
def opened(built, source, range_columns):
    out, lib, _ = built
    index = lib.sc_open(os.fsencode(out), os.fsencode(source[3])); assert index
    handles = {}
    column = pages = None
    try:
        for name, item in range_columns[0].items():
            handles[name] = lib.sc_range_open(index, os.fsencode(item['path'])); assert handles[name]
        column = lib.sc_category_open(index, os.fsencode(range_columns[1])); assert column
        pages = lib.sc_prefix_pages_open(index, os.fsencode(range_columns[3])); assert pages
        yield lib, index, handles, column, pages
    finally:
        if pages:
            lib.sc_prefix_pages_close(pages)
        if column:
            lib.sc_category_close(column)
        for handle in handles.values():
            lib.sc_range_close(handle)
        lib.sc_close(index)


SCALAR_CASES = [
    ('integer', None, None, True, True),
    ('integer', -(2**63), -(2**63), True, True),
    ('integer', 2**63-1, 2**63-1, True, True),
    ('integer', 2**53, 2**53+1, False, True),
    ('integer', -(2**53)-1, -(2**53), True, False),
    ('integer', -200, 200, True, True),
    ('integer', 4, 4, False, True),
    ('integer', 10, -10, True, True),
    ('integer', None, -(2**63), True, False),
    ('integer', 2**63-1, None, False, True),
    ('float', -0.0, 0.0, True, True),
    ('float', -0.0, 0.0, False, True),
    ('float', -np.nextafter(0., 1.), np.nextafter(0., 1.), True, True),
    ('float', 0.0, np.nextafter(0., 1.), False, True),
    ('float', np.nextafter(1., 0.), np.nextafter(1., 2.), False, False),
    ('float', -np.finfo('f8').max, np.finfo('f8').max, True, True),
    ('date', -1, 0, True, True),
    ('date', 9_025_257_600_123_457, 9_025_257_602_123_459, True, True),
    ('date', -(2**63), 2**63-1, True, True),
    ('missing', None, None, True, True),
]


@pytest.mark.parametrize('name,lower,upper,li,ui', SCALAR_CASES)
def test_range_matches_independent_scalar_and_vector_truth(opened, source, range_columns, name, lower, upper, li, ui):
    lib, index, handles, _, pages = opened
    item = range_columns[0][name]
    allowed = eligible(item, lower, upper, li, ui)
    p = pred(handles[name], item['kind'], lower, upper, li, ui)
    vector = source[4][3]
    dense = query(lib, index, vector, [p])
    sparse = query(lib, index, vector, [p], pages=pages)
    expected, scores = CAT.oracle(source, vector, allowed)
    assert dense[0] == len(expected)
    CAT.assert_truth(dense, expected, scores)
    assert_exact(sparse, dense)
    assert dense[3].stage1_scored == dense[4].matched_assignments == int(allowed.sum()) * 2
    assert dense[3].rerank_reads == int(allowed.sum())


@pytest.mark.parametrize('paged', [False, True])
def test_category_and_two_ranges_intersect_before_pool(opened, source, range_columns, paged):
    lib, index, handles, category, pages = opened
    predicates = [pred(handles['integer'], I64, -400, 300, False, True),
                  pred(handles['float'], F64, -20.0, 60.0, True, False)]
    allowed = (eligible(range_columns[0]['integer'], -400, 300, False, True) &
               eligible(range_columns[0]['float'], -20., 60., True, False) &
               np.isin(range_columns[2], [1, 3]))
    actual = query(lib, index, source[4][2], predicates, columns=[category], categories=[[1, 3]],
                   pages=pages if paged else None)
    expected, scores = CAT.oracle(source, source[4][2], allowed)
    assert actual[0] == len(expected)
    CAT.assert_truth(actual, expected, scores)
    assert actual[3].stage1_scored == int(allowed.sum()) * 2


def test_rare_range_is_applied_before_small_candidate_pool(opened, source, range_columns):
    lib, index, handles, _, pages = opened
    allowed = eligible(range_columns[0]['rare'], 777, 777)
    expected, scores = CAT.oracle(source, source[4][3], allowed)
    for page_handle in (None, pages):
        actual = query(lib, index, source[4][3], [pred(handles['rare'], I64, 777, 777)],
                       pages=page_handle, pool=20, rr=10)
        assert actual[0] == 7
        CAT.assert_truth(actual, expected, scores)
        assert actual[3].stage1_scored == actual[3].stage2_scored == 14
        assert actual[3].rerank_reads == 7


def test_unfiltered_and_all_present_range_retain_original_results(opened, source):
    lib, index, handles, category, pages = opened
    vector = source[4][1]
    reference = BASE.query(lib, index, vector, 9, 256, rr=64)
    for predicates in ([], [pred(handles['all'], I64)]):
        for page_handle in (None, pages):
            actual = query(lib, index, vector, predicates, pages=page_handle, pool=256, rr=64)
            assert_exact(actual, reference)
    old_category = CAT.filtered(lib, index, vector, [category], [[1, 3]], pool=256, rr=64)
    new_category = query(lib, index, vector, [], columns=[category], categories=[[1, 3]], pool=256, rr=64)
    assert_exact(new_category, old_category)


def test_info_and_sources_remain_unchanged(opened, built, source, range_columns):
    lib, _, handles, _, _ = opened
    before = BASE.hashes(built[0]), BASE.hashes(source[0])
    for name, handle in handles.items():
        info = (C.c_uint64 * 6)()
        assert lib.sc_range_info(handle, info) == 0
        item = range_columns[0][name]
        assert list(info[:3]) == [1536, 9, item['kind']]
        assert info[3] == item['path'].stat().st_size
        assert 0 < info[4] < 65536
        assert info[5] in (0, 1)
    assert (BASE.hashes(built[0]), BASE.hashes(source[0])) == before


@pytest.mark.parametrize('fault', ['short-values', 'long-values', 'short-validity', 'long-validity',
                                   'invalid-validity', 'nan', 'posinf', 'neginf', 'invalid-kind'])
def test_invalid_scalar_import_fails_without_published_output(opened, tmp_path, fault):
    lib, index, *_ = opened
    values, validity, kind = np.arange(1536, dtype='<f8'), np.ones(1536, 'u1'), F64
    if fault == 'short-values': values = values[:-1]
    elif fault == 'long-values': values = np.append(values, 0.)
    elif fault == 'short-validity': validity = validity[:-1]
    elif fault == 'long-validity': validity = np.append(validity, np.uint8(1))
    elif fault == 'invalid-validity': validity[700] = 2
    elif fault in ('nan', 'posinf', 'neginf'): values[700] = {'nan': np.nan, 'posinf': np.inf, 'neginf': -np.inf}[fault]
    else: kind = 99
    raw, valid, output = tmp_path / 'values.bin', tmp_path / 'valid.bin', tmp_path / 'output.range'
    values.tofile(raw); validity.tofile(valid)
    assert lib.sc_range_build(index, os.fsencode(raw), os.fsencode(valid), os.fsencode(output), kind) < 0
    assert not output.exists()


def test_nullable_validity_and_missing_nonfinite_payload(opened, source, tmp_path):
    lib, index, *_ = opened
    raw, valid, output = tmp_path / 'raw.bin', tmp_path / 'valid.bin', tmp_path / 'range.bin'
    values = np.arange(1536, dtype='<f8'); values.tofile(raw)
    assert lib.sc_range_build(index, os.fsencode(raw), None, os.fsencode(output), F64) == 0
    column = lib.sc_range_open(index, os.fsencode(output)); assert column
    try:
        assert query(lib, index, source[4][1], [pred(column, F64)])[3].stage1_scored == 3072
    finally:
        lib.sc_range_close(column)
    values[0] = np.nan; values.tofile(raw)
    present = np.ones(1536, 'u1'); present[0] = 0; present.tofile(valid)
    output2 = tmp_path / 'missing.range'
    assert lib.sc_range_build(index, os.fsencode(raw), os.fsencode(valid), os.fsencode(output2), F64) == 0
    column = lib.sc_range_open(index, os.fsencode(output2)); assert column
    try:
        assert query(lib, index, source[4][1], [pred(column, F64)])[3].stage1_scored == 3070
    finally:
        lib.sc_range_close(column)


def test_existing_range_is_never_overwritten(opened, range_columns):
    lib, index, *_ = opened
    item = range_columns[0]['integer']; before = item['path'].read_bytes()
    assert lib.sc_range_build(index, os.fsencode(item['raw']), os.fsencode(item['validity']),
                              os.fsencode(item['path']), I64) < 0
    assert item['path'].read_bytes() == before


@pytest.mark.parametrize('fault', ['unknown-flags', 'inclusive-without-bound', 'reserved', 'null-column',
                                   'nan-lower', 'inf-upper', 'wrong-owner'])
def test_bad_predicates_rejected_without_breaking_queue(opened, source, built, fault):
    lib, index, handles, _, _ = opened
    p = pred(handles['float'], F64, 0.0, 10.0)
    other = None
    if fault == 'unknown-flags': p.flags |= 16
    elif fault == 'inclusive-without-bound': p.flags = 4
    elif fault == 'reserved': p.reserved = 1
    elif fault == 'null-column': p.column = None
    elif fault == 'nan-lower': p.lower = bits(float('nan'), F64)
    elif fault == 'inf-upper': p.upper = bits(float('inf'), F64)
    elif fault == 'wrong-owner':
        other = lib.sc_open(os.fsencode(built[0]), os.fsencode(source[3])); assert other
    try:
        actual = query(lib, other or index, source[4][1], [p])
        assert actual[0] < 0
        assert actual[3].stage1_reads == actual[3].stage2_reads == actual[3].rerank_reads == 0
        assert query(lib, index, source[4][1], [pred(handles['all'], I64)])[0] == 10
    finally:
        if other: lib.sc_close(other)


@pytest.mark.parametrize('fault', ['header', 'truncated', 'trailing'])
def test_structurally_corrupt_range_rejected(opened, range_columns, tmp_path, fault):
    lib, index, *_ = opened
    data = bytearray(range_columns[0]['integer']['path'].read_bytes())
    if fault == 'header': data[0] ^= 1
    elif fault == 'truncated': del data[-1]
    else: data += b'\0'
    path = tmp_path / 'corrupt.range'; path.write_bytes(data)
    handle = lib.sc_range_open(index, os.fsencode(path))
    if handle: lib.sc_range_close(handle)
    assert not handle


def test_changed_index_fingerprint_rejects_range(built, source, range_columns, tmp_path):
    out, lib, _ = built
    copy = tmp_path / 'changed'; shutil.copytree(out, copy)
    data = bytearray((copy / 'meta.bin').read_bytes())
    k = struct.unpack_from('<Q', data, 16)[0]
    data[96 + 32 * k] ^= 1
    lib.XXH64.argtypes = [C.c_void_p, C.c_size_t, C.c_uint64]; lib.XXH64.restype = C.c_uint64
    buffer = C.create_string_buffer(bytes(data[:-8]))
    struct.pack_into('<Q', data, len(data)-8, lib.XXH64(buffer, len(data)-8, 0))
    (copy / 'meta.bin').write_bytes(data)
    other = lib.sc_open(os.fsencode(copy), os.fsencode(source[3])); assert other
    try:
        column = lib.sc_range_open(other, os.fsencode(range_columns[0]['integer']['path']))
        if column: lib.sc_range_close(column)
        assert not column
    finally:
        lib.sc_close(other)


@pytest.mark.parametrize('fault', ['directory', 'payload', 'truncated-after-open'])
def test_range_payload_corruption_fails_closed(opened, source, range_columns, tmp_path, fault):
    lib, index, *_ = opened
    data = bytearray(range_columns[0]['all']['path'].read_bytes())
    if fault == 'directory': data[72 + 8] ^= 1
    elif fault == 'payload': data[struct.unpack_from('<Q', data, 72)[0]] ^= 1
    path = tmp_path / 'damaged.range'; path.write_bytes(data)
    column = lib.sc_range_open(index, os.fsencode(path))
    if not column:
        assert fault == 'directory'
        return
    try:
        assert fault != 'directory'
        if fault == 'truncated-after-open':
            with path.open('r+b') as stream:
                stream.truncate(72 + 9 * 48)
                stream.flush(); os.fsync(stream.fileno())
        actual = query(lib, index, source[4][1], [pred(column, I64)])
        assert actual[0] < 0
    finally:
        lib.sc_range_close(column)


def test_range_io_buffered_and_direct_are_identical(opened, source, range_columns, monkeypatch):
    lib, index, handles, _, pages = opened
    monkeypatch.setenv('FISSIONDB_CATEGORY_DIRECT', '1')
    monkeypatch.delenv('FISSIONDB_CATEGORY_BUFFERED', raising=False)
    direct = lib.sc_range_open(index, os.fsencode(range_columns[0]['integer']['path'])); assert direct
    try:
        info = (C.c_uint64 * 6)(); assert lib.sc_range_info(direct, info) == 0
        assert info[5] == 1
        for page_handle in (None, pages):
            before = query(lib, index, source[4][1], [pred(handles['integer'], I64, -50, 50)], pages=page_handle)
            after = query(lib, index, source[4][1], [pred(direct, I64, -50, 50)], pages=page_handle)
            assert_exact(after, before)
    finally:
        lib.sc_range_close(direct)


def test_zero_match_intersection_decodes_masks_but_reads_no_sparse_prefix(opened, source):
    lib, index, handles, _, pages = opened
    predicates = [pred(handles['all'], I64, lower=100), pred(handles['all'], I64, upper=-100)]
    dense = query(lib, index, source[4][1], predicates)
    sparse = query(lib, index, source[4][1], predicates, pages=pages)
    assert_exact(sparse, dense)
    assert dense[0] == 0
    assert sparse[4].eligible_cells == 8
    assert sparse[4].matched_assignments == sparse[3].stage1_scored == 0
    assert sparse[3].stage1_reads == sparse[3].stage1_bytes == 0
    assert sparse[3].stage2_reads == sparse[3].rerank_reads == 0


@pytest.mark.parametrize('with_category', [False, True])
def test_combined_field_limit_rejected_before_io(opened, source, with_category):
    lib, index, handles, category, _ = opened
    predicates = [pred(handles['all'], I64)] * (8 if with_category else 9)
    actual = query(lib, index, source[4][1], predicates,
                   columns=[category] if with_category else [], categories=[[1]] if with_category else [])
    assert actual[0] < 0
    assert actual[3].stage1_reads == actual[3].stage2_reads == actual[3].rerank_reads == 0


API_SPEC = importlib.util.spec_from_file_location('static_range_public_api', HERE / 'range_api.py')
API = importlib.util.module_from_spec(API_SPEC)
API_SPEC.loader.exec_module(API)
PAGES_SPEC = importlib.util.spec_from_file_location('range_large_fixture', HERE / 'test_static_category_pages.py')
PAGES = importlib.util.module_from_spec(PAGES_SPEC)
PAGES_SPEC.loader.exec_module(PAGES)
expanded = PAGES.expanded


@pytest.mark.parametrize('path_type', [str, Path])
def test_public_where_adapter_matches_native_mixed_predicates(opened, source, built, path_type):
    lib, index, handles, category, pages = opened
    # A separate ctypes binding preserves this module's own Stats class binding.
    public = API.bind(path_type(lib._name), built[2])
    fields = {'integer': (handles['integer'], 'int64'), 'price': (handles['float'], 'float64'),
              'category': (category, 'category')}
    condition = {'integer': {'gte': -200, '<': 400}, 'price': {'range': [-30., 50.]},
                 'category': {'in': [1, 3]}}
    native = query(lib, index, source[4][2], [pred(handles['integer'], I64, -200, 400, True, False),
        pred(handles['float'], F64, -30., 50.)], columns=[category], categories=[[1, 3]], pages=pages)
    ids, scores, stats, metadata = API.search_where(public, index, source[4][2], fields, condition,
        pages=pages, probes=9, pool=8192, rerank=1536)
    np.testing.assert_array_equal(ids, native[1]); np.testing.assert_array_equal(scores, native[2])
    assert stats.stage1_scored == native[3].stage1_scored
    assert metadata.matched_assignments == native[4].matched_assignments
    with pytest.raises(ValueError, match='Unknown'):
        API.search_where(public, index, source[4][2], fields, {'absent': {'eq': 1}})
    with pytest.raises(ValueError, match='1024'):
        API.search_where(public, index, source[4][2][:768], fields, condition)


@pytest.mark.parametrize('corrupt', [False, True])
def test_ranges_across_batches_and_corruption_cleanup(expanded, source, tmp_path, corrupt):
    out, lib, _, _, pages_path, *_ = expanded
    bind(lib)
    index = lib.sc_open(os.fsencode(out), os.fsencode(source[3])); assert index
    raw, destination = tmp_path / 'ids.i64', tmp_path / 'ids.range'
    np.arange(1536, dtype='<i8').tofile(raw)
    column = pages = category = None
    try:
        assert lib.sc_range_build(index, os.fsencode(raw), None, os.fsencode(destination), I64) == 0
        column = lib.sc_range_open(index, os.fsencode(destination)); assert column
        pages = lib.sc_prefix_pages_open(index, os.fsencode(pages_path)); assert pages
        category = lib.sc_category_open(index, os.fsencode(out / 'category-0.bin')); assert category
        dense = query(lib, index, source[4][1], [pred(column, I64, 7, 7)], probes=130, pool=400, rr=100)
        sparse = query(lib, index, source[4][1], [pred(column, I64, 7, 7)], pages=pages, probes=130, pool=400, rr=100)
        categorical = CAT.filtered(lib, index, source[4][1], [category], [[2]], probes=130, pool=400, rr=100)
        assert_exact(sparse, dense); assert_exact(sparse, categorical)
        assert sparse[1].tolist() == [7]
        assert sparse[3].stage1_scored == 129
        assert sparse[3].stage1_reads == 129
        assert sparse[3].stage1_bytes == 129 * 4096
        if corrupt:
            data = destination.read_bytes()
            k = struct.unpack_from('<Q', data, 4 * 8)[0]
            with destination.open('r+b') as stream:
                for cell in range(k):
                    offset, count = struct.unpack_from('<Q', data, 72 + cell * 48)[0], struct.unpack_from('<I', data, 72 + cell * 48 + 32)[0]
                    if not count: continue
                    stream.seek(offset); byte = stream.read(1); stream.seek(offset)
                    stream.write(bytes([byte[0] ^ 1]))
                stream.flush(); os.fsync(stream.fileno())
            # Next metadata batch is decoded while the current sparse prefix
            # reads are in flight. An error must drain pending reads before free.
            assert query(lib, index, source[4][1], [pred(column, I64, 7, 7)],
                         pages=pages, probes=130, pool=400, rr=100)[0] < 0
    finally:
        if category: lib.sc_category_close(category)
        if pages: lib.sc_prefix_pages_close(pages)
        if column: lib.sc_range_close(column)
        lib.sc_close(index)


def test_native_metadata_handles_cannot_cross_types(opened, source):
    lib, index, handles, category, _ = opened
    info = (C.c_uint64 * 6)()
    assert lib.sc_category_info(handles['integer'], info) < 0
    assert lib.sc_range_info(category, info) < 0
    # Previously a range header could be mistaken for a category header and
    # its kind interpreted as cardinality, reading a nonexistent value table.
    bad_category = CAT.filtered(lib, index, source[4][1], [handles['integer']], [[1]])
    assert bad_category[0] < 0
    assert bad_category[3].stage1_reads == bad_category[3].stage2_reads == bad_category[3].rerank_reads == 0
    bad_range = query(lib, index, source[4][1], [pred(category, I64, 0, 1)])
    assert bad_range[0] < 0
    assert bad_range[3].stage1_reads == bad_range[3].stage2_reads == bad_range[3].rerank_reads == 0
    # Argument rejection does not poison a healthy index queue.
    assert CAT.filtered(lib, index, source[4][1], [category], [[1]])[0] == 10
    assert query(lib, index, source[4][1], [pred(handles['all'], I64)])[0] == 10


@pytest.mark.parametrize('source_name,declared_kind', [
    ('float', 'int64'), ('float', 'timestamp'), ('integer', 'float64'),
    ('date', 'int64'), ('integer', 'category'), ('category', 'float64'),
])
def test_public_adapter_rejects_handle_kind_mismatch(opened, source, built, source_name, declared_kind):
    lib, index, handles, category, _ = opened
    public = API.bind(lib._name, built[2])
    handle = category if source_name == 'category' else handles[source_name]
    with pytest.raises(ValueError):
        API.search_where(public, index, source[4][1], {'wrong': (handle, declared_kind)},
                         {'wrong': {'eq': 1}}, probes=9, pool=256, rerank=64)


@pytest.mark.parametrize('name', ['integer', 'float', 'date', 'missing', 'all', 'rare'])
def test_dictionary_and_raw_import_produce_identical_sidecar_bytes(opened, range_columns, tmp_path, monkeypatch, name):
    lib, index, *_ = opened
    item = range_columns[0][name]
    raw_before, valid_before = item['raw'].read_bytes(), item['validity'].read_bytes()
    raw_output, fast_output = tmp_path / 'raw.range', tmp_path / 'dictionary.range'
    monkeypatch.setenv('FISSIONDB_RANGE_RAW_BUILD', '1')
    assert lib.sc_range_build(index, os.fsencode(item['raw']), os.fsencode(item['validity']),
                             os.fsencode(raw_output), item['kind']) == 0
    monkeypatch.delenv('FISSIONDB_RANGE_RAW_BUILD', raising=False)
    assert lib.sc_range_build(index, os.fsencode(item['raw']), os.fsencode(item['validity']),
                             os.fsencode(fast_output), item['kind']) == 0
    # This compares header, directory, validity bits, every scalar key and every
    # checksum; the two representations must be literally the same disk format.
    assert fast_output.read_bytes() == raw_output.read_bytes()
    assert item['raw'].read_bytes() == raw_before
    assert item['validity'].read_bytes() == valid_before


def test_dictionary_and_raw_import_match_with_absent_nan_and_signed_zero(opened, tmp_path, monkeypatch):
    lib, index, *_ = opened
    values = np.arange(1536, dtype='<f8') / 7
    values[:8] = [np.nan, -0.0, 0.0, np.inf, -np.inf, np.nan, np.nextafter(0., 1.), -np.nextafter(0., 1.)]
    valid = np.ones(1536, 'u1'); valid[[0, 3, 4, 5]] = 0
    raw, present = tmp_path / 'values.f64', tmp_path / 'valid.u8'
    values.tofile(raw); valid.tofile(present)
    outputs = [tmp_path / 'raw.range', tmp_path / 'dictionary.range']
    for forced, output in zip((True, False), outputs):
        if forced: monkeypatch.setenv('FISSIONDB_RANGE_RAW_BUILD', '1')
        else: monkeypatch.delenv('FISSIONDB_RANGE_RAW_BUILD', raising=False)
        assert lib.sc_range_build(index, os.fsencode(raw), os.fsencode(present), os.fsencode(output), F64) == 0
    assert outputs[0].read_bytes() == outputs[1].read_bytes()
    assert raw.read_bytes() == values.tobytes()
    assert present.read_bytes() == valid.tobytes()
