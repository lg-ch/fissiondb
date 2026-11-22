"""Bounded wider vector lists for fusion, with unchanged candidate and IO paths."""
import ctypes as C
import importlib.util
import os
from pathlib import Path
import shutil
import struct

import numpy as np
import pytest

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location('topk_ranges_fixture', HERE / 'test_static_ranges.py')
RANGE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RANGE)
BASE, CAT = RANGE.BASE, RANGE.CAT
libraries, source, built = BASE.libraries, BASE.source, BASE.built
range_columns, opened = RANGE.range_columns, RANGE.opened

COUNTERS = ('stage1_scored', 'stage1_reads', 'stage1_bytes', 'stage2_scored',
            'stage2_reads', 'stage2_bytes', 'rerank_reads', 'rerank_bytes')


def bind(lib):
    RANGE.bind(lib)
    lib.sc_query_k.argtypes = lib.sc_query.argtypes[:5] + [C.c_uint32] + lib.sc_query.argtypes[5:]
    lib.sc_query_k.restype = C.c_int
    lib.sc_query_where_k.argtypes = lib.sc_query_where.argtypes[:5] + [C.c_uint32] + lib.sc_query_where.argtypes[5:]
    lib.sc_query_where_k.restype = C.c_int
    return lib


def query(lib, index, vector, top_k, *, rr=400, predicates=(), columns=(),
          categories=(), pages=None, direct=False):
    bind(lib)
    # Output guards also prove that a wider caller buffer is not overrun.
    size = min(max(top_k, 1), 400)
    ids, scores = np.full(size + 2, 0xFEEDFACE, 'u4'), np.full(size + 2, -12345.0, 'f4')
    stats, metadata = BASE.RUN.Stats(), CAT.CategoryStats()
    out, values = ids.ctypes.data + 4, scores.ctypes.data + 4
    if direct:
        n = lib.sc_query_k(index, vector.ctypes.data, 9, 8192, rr, top_k,
                           out, values, C.byref(stats))
    else:
        cols = (C.c_void_p * len(columns))(*columns)
        flat = [v for group in categories for v in group]
        vals = (C.c_uint32 * len(flat))(*flat)
        lens = (C.c_uint32 * len(categories))(*(len(v) for v in categories))
        predicates = (RANGE.RangePredicate * len(predicates))(*predicates)
        n = lib.sc_query_where_k(index, vector.ctypes.data, 9, 8192, rr, top_k,
            cols, vals, lens, len(columns), predicates, len(predicates), out, values,
            C.byref(stats), C.byref(metadata), pages)
    assert ids[0] == ids[-1] == 0xFEEDFACE
    assert scores[0] == scores[-1] == -12345.0
    assert n <= size
    if n < 0:
        assert np.all(ids == 0xFEEDFACE) and np.all(scores == -12345.0)
    return n, ids[1:1+max(0, n)].copy(), scores[1:1+max(0, n)].copy(), stats, metadata


def same_counters(left, right):
    for name in COUNTERS:
        assert getattr(left[3], name) == getattr(right[3], name), name


def prefix_equal(left, right):
    assert left[0] >= 0 and left[0] <= right[0]
    np.testing.assert_array_equal(left[1], right[1][:left[0]])
    np.testing.assert_array_equal(left[2], right[2][:left[0]])
    same_counters(left, right)


def test_unfiltered_wider_lists_preserve_top10_candidates_io_and_owned_bytes(opened, source):
    lib, index, *_ = opened
    for vector in source[4][:4]:
        old = BASE.query(lib, index, vector, 9, 8192, rr=400)
        widest = query(lib, index, vector, 400, direct=True)
        assert widest[0] == 400 and len(set(widest[1])) == 400
        assert np.all(np.diff(widest[2]) <= 0)
        for k in (1, 10, 100, 400):
            current = query(lib, index, vector, k, direct=True)
            assert current[0] == k
            prefix_equal(current, widest)
            if k == 10:
                prefix_equal(old, current)
            assert current[3].owned_bytes == old[3].owned_bytes + (k * 8 if k > 10 else 0)
            routed = query(lib, index, vector, k)
            prefix_equal(current, routed)
            assert current[3].owned_bytes == routed[3].owned_bytes


@pytest.mark.parametrize('case', ['category', 'range', 'both'])
def test_filtered_windows_dense_paged_and_legacy_top10_match(opened, source, case):
    lib, index, ranges, category, pages = opened
    vector = source[4][3]
    predicates = [RANGE.pred(ranges['integer'], RANGE.I64, -500, 500)] if case != 'category' else []
    columns, categories = ([category], [[1, 2, 3]]) if case != 'range' else ([], [])
    options = dict(predicates=predicates, columns=columns, categories=categories)
    old = RANGE.query(lib, index, vector, predicates, columns=columns, categories=categories, rr=400)
    wide = query(lib, index, vector, 400, **options)
    assert wide[0] >= 100
    for page_handle in (None, pages):
        for k in (1, 10, 100, 400):
            actual = query(lib, index, vector, k, pages=page_handle, **options)
            np.testing.assert_array_equal(actual[1], wide[1][:k])
            np.testing.assert_array_equal(actual[2], wide[2][:k])
            # Sparse pages may change prefix IO, never scoring or later IO.
            for name in COUNTERS:
                if name not in ('stage1_reads', 'stage1_bytes'):
                    assert getattr(actual[3], name) == getattr(wide[3], name)
            if k == 10:
                np.testing.assert_array_equal(old[1], actual[1])
                np.testing.assert_array_equal(old[2], actual[2])


@pytest.mark.parametrize('name,count', [('rare', 7), ('missing', 0)])
def test_short_filtered_window_and_empty_results(opened, source, name, count):
    lib, index, ranges, _, pages = opened
    p = RANGE.pred(ranges[name], RANGE.I64, 777, 777) if name == 'rare' else RANGE.pred(ranges[name], RANGE.I64)
    for page_handle in (None, pages):
        result = query(lib, index, source[4][3], 100, predicates=[p], pages=page_handle)
        assert result[0] == count
        assert len(set(result[1])) == count


@pytest.mark.parametrize('k', [0, 401, 0xFFFFFFFF])
@pytest.mark.parametrize('direct', [False, True])
def test_invalid_top_k_fails_before_writing_output(opened, source, k, direct):
    lib, index, *_ = opened
    assert query(lib, index, source[4][0], k, direct=direct)[0] < 0


def test_python_wrapper_wider_window_and_old_library_fallback(opened, source):
    import range_api as api
    fixture_lib, index, ranges, category, pages = opened
    lib = api.bind(fixture_lib._name, fixture_lib.sc_bits())
    fields = {'number': (ranges['integer'], 'int64'), 'category': (category, 'category')}
    where = {'number': {'gte': -500, 'lt': 500}, 'category': {'in': [1, 2, 3]}}
    opts = dict(pages=pages, probes=9, pool=8192, rerank=400)
    old = api.search_where(lib, index, source[4][0], fields, where, **opts)
    wide = api.search_where(lib, index, source[4][0], fields, where, top_k=100, **opts)
    assert len(wide[0]) == 100
    np.testing.assert_array_equal(old[0], wide[0][:10])
    np.testing.assert_array_equal(old[1], wide[1][:10])
    for k in (0, -1, 401, True, np.bool_(False), 1.2):
        with pytest.raises((ValueError, TypeError)):
            api.search_where(lib, index, source[4][0], fields, where, top_k=k, **opts)

    class OldLibrary:
        def __getattr__(self, name):
            if name in ('sc_query_where_k', 'sc_query_k'):
                raise AttributeError(name)
            return getattr(lib, name)
    old_lib = OldLibrary()
    same = api.search_where(old_lib, index, source[4][0], fields, where, **opts)
    np.testing.assert_array_equal(same[0], old[0])
    np.testing.assert_array_equal(same[1], old[1])
    with pytest.raises(ValueError, match='only supports top_k=10'):
        api.search_where(old_lib, index, source[4][0], fields, where, top_k=100, **opts)


@pytest.mark.parametrize('fault', ['suffix', 'base'])
@pytest.mark.parametrize('paged', [False, True])
def test_wider_heap_late_io_error_is_not_partial_success(built, source, tmp_path, fault, paged):
    original, lib, _ = built
    bind(lib)
    out = tmp_path / 'private'; shutil.copytree(original, out)
    base = tmp_path / 'base.f16bin'; shutil.copyfile(source[3], base)
    meta = bytearray((out / 'meta.bin').read_bytes()); stat = base.stat()
    struct.pack_into('<QQQ', meta, 9*8, stat.st_size, stat.st_dev, stat.st_ino)
    lib.XXH64.argtypes = [C.c_void_p, C.c_size_t, C.c_uint64]; lib.XXH64.restype = C.c_uint64
    struct.pack_into('<Q', meta, len(meta)-8, lib.XXH64(bytes(meta[:-8]), len(meta)-8, 0))
    (out / 'meta.bin').write_bytes(meta)
    handle = lib.sc_open(os.fsencode(out), os.fsencode(base)); assert handle
    column = pages = None
    try:
        raw, col, sidecar = out/'input.raw', out/'value.range', out/'pages.bin'
        np.arange(1536, dtype='<i8').tofile(raw)
        assert lib.sc_range_build(handle, os.fsencode(raw), None, os.fsencode(col), RANGE.I64) == 0
        column = lib.sc_range_open(handle, os.fsencode(col)); assert column
        if paged:
            assert lib.sc_prefix_pages_build(handle, os.fsencode(sidecar)) == 0
            pages = lib.sc_prefix_pages_open(handle, os.fsencode(sidecar)); assert pages
        assert lib.rc_configure_io(handle, 2, 32, 0, 1) == 0
        options = dict(predicates=[RANGE.pred(column, RANGE.I64)], pages=pages)
        assert query(lib, handle, source[4][0], 100, **options)[0] == 100
        damaged = out/'suffix.bin' if fault == 'suffix' else base
        with damaged.open('r+b') as f:
            f.truncate(0); f.flush(); os.fsync(f.fileno())
        assert query(lib, handle, source[4][0], 100, **options)[0] < 0
    finally:
        if pages: lib.sc_prefix_pages_close(pages)
        if column: lib.sc_range_close(column)
        lib.sc_close(handle)
