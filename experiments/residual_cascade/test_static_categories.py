"""Categorical pushdown on frozen cascade fixtures, without production datasets.

The exhaustive oracle reads the stored float16 rows and uses the same declared
metric as the frozen engine: their dot product with a normalized query. Category
truth is derived independently from the document columns, never from cell masks.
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
SPEC = importlib.util.spec_from_file_location('static_category_fixture', HERE / 'test_static_cascade.py')
BASE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BASE)
# Reuse the real frozen build, including duplicate assignments and an empty cell.
libraries, source, built = BASE.libraries, BASE.source, BASE.built
MISSING = np.uint32(2**32 - 1)


class CategoryStats(C.Structure):
    _fields_ = [(name, C.c_uint64) for name in (
        'directory_bytes', 'scratch_bytes', 'metadata_reads', 'metadata_bytes',
        'eligible_cells', 'matched_assignments', 'decoded_assignments', 'metadata_ns')]


def category_bind(lib):
    lib.sc_category_build.argtypes = [C.c_void_p, C.c_char_p, C.c_char_p, C.c_uint32]
    lib.sc_category_build.restype = C.c_int
    lib.sc_category_open.argtypes = [C.c_void_p, C.c_char_p]
    lib.sc_category_open.restype = C.c_void_p
    lib.sc_category_close.argtypes = [C.c_void_p]
    lib.sc_category_info.argtypes = [C.c_void_p, C.POINTER(C.c_uint64)]
    lib.sc_query_filtered.argtypes = (
        [C.c_void_p, C.c_void_p] + [C.c_uint32] * 3
        + [C.POINTER(C.c_void_p), C.POINTER(C.c_uint32), C.POINTER(C.c_uint32), C.c_uint32]
        + [C.c_void_p, C.c_void_p, C.POINTER(BASE.RUN.Stats), C.POINTER(CategoryStats)])
    lib.sc_query_filtered.restype = C.c_int
    return lib


def filtered(lib, handle, vector, columns, predicates, *, probes=9, pool=8192, rr=1536):
    assert len(columns) == len(predicates)
    cols = (C.c_void_p * len(columns))(*columns)
    flat = [value for group in predicates for value in group]
    vals = (C.c_uint32 * len(flat))(*flat)
    lens = (C.c_uint32 * len(predicates))(*(len(group) for group in predicates))
    ids = np.full(10, MISSING, np.uint32)
    scores = np.full(10, np.nan, np.float32)
    stats, cats = BASE.RUN.Stats(), CategoryStats()
    rc = lib.sc_query_filtered(handle, vector.ctypes.data, probes, pool, rr,
                               cols, vals, lens, len(columns), ids.ctypes.data,
                               scores.ctypes.data, C.byref(stats), C.byref(cats))
    return rc, ids[:max(0, rc)].copy(), scores[:max(0, rc)].copy(), stats, cats


def oracle(source, vector, eligible):
    raw = np.fromfile(source[3], dtype='<f2', offset=8).reshape(-1, 1024).astype('f8')
    q = vector.astype('f8')
    q /= np.linalg.norm(q)
    scores = raw @ q
    ids = np.flatnonzero(eligible)
    ordered = ids[np.lexsort((ids, -scores[ids]))][:10]
    return ordered, scores[ordered]


def assert_truth(actual, expected, scores):
    # Native float32 decoding/SIMD and the independent float64 oracle can swap
    # neighbours whose scores differ by less than 1e-6. Keep exact top-k set
    # equality, verify every score by ID, and permit only that numerical margin.
    np.testing.assert_array_equal(np.sort(actual[1]), np.sort(expected))
    truth = dict(zip(expected.tolist(), scores.tolist()))
    aligned = np.asarray([truth[int(doc)] for doc in actual[1]])
    np.testing.assert_allclose(actual[2], aligned, rtol=2e-5, atol=2e-6)
    assert np.all(np.diff(actual[2]) <= 0)
    assert np.all(np.diff(aligned) <= 2e-6)


@pytest.fixture(scope='module')
def columns(built, source, tmp_path_factory):
    out, lib, bits = built
    category_bind(lib)
    directory = tmp_path_factory.mktemp(f'static-categories-{bits}')
    ids = np.arange(1536, dtype=np.uint32)
    first, second = ids % 5, (ids // 5) % 3
    first[ids % 17 == 0] = MISSING
    second[ids % 19 == 0] = MISSING
    # Exactly seven matches, chosen far from the query's nearest neighbours.
    # Their fourteen assignments fit in a pool of twenty after pushdown only.
    q = source[4][3]
    raw = np.fromfile(source[3], dtype='<f2', offset=8).reshape(-1, 1024).astype('f8')
    rare = np.zeros(len(ids), dtype=np.uint32)
    rare[np.argsort(raw @ q.astype('f8'))[:7]] = 1
    all_pass = np.zeros(len(ids), dtype=np.uint32)
    cell_only = np.full(len(ids), MISSING, dtype=np.uint32)
    cell_only[ids % 8 == 0] = 0  # Every matching ID is assigned to cells 0 and 1.
    arrays = [first, second, rare, all_pass, cell_only]
    cardinalities = [5, 3, 2, 1, 1]
    source_before, output_before = BASE.hashes(source[0]), BASE.hashes(out)
    paths = []
    handle = lib.sc_open(os.fsencode(out), os.fsencode(source[3]))
    assert handle
    try:
        for i, (values, cardinality) in enumerate(zip(arrays, cardinalities)):
            input_path, column_path = directory / f'input-{i}.u32', directory / f'column-{i}.bin'
            values.astype('<u4').tofile(input_path)
            assert lib.sc_category_build(handle, os.fsencode(input_path), os.fsencode(column_path), cardinality) == 0
            paths.append(column_path)
    finally:
        lib.sc_close(handle)
    assert BASE.hashes(source[0]) == source_before
    assert BASE.hashes(out) == output_before
    return paths, arrays, cardinalities


@pytest.fixture
def opened(built, source, columns):
    out, lib, _ = built
    handle = lib.sc_open(os.fsencode(out), os.fsencode(source[3]))
    assert handle
    handles = []
    try:
        for path in columns[0]:
            column = lib.sc_category_open(handle, os.fsencode(path))
            assert column
            handles.append(column)
        yield lib, handle, handles
    finally:
        for column in handles:
            lib.sc_category_close(column)
        lib.sc_close(handle)


@pytest.mark.parametrize('fields,predicates', [
    ([0], [[2]]),                     # equality
    ([0], [[1, 3]]),                  # IN
    ([0], [[1, 1, 3, 999]]),          # duplicate/unknown OR terms
    ([0, 1], [[1, 3], [0, 2]]),      # AND of two IN predicates
    ([0], [[0, 1, 2, 3, 4]]),        # missing documents remain excluded
])
def test_full_pool_matches_independent_filtered_truth(opened, source, columns, fields, predicates):
    lib, handle, handles = opened
    eligible = np.ones(1536, bool)
    for field, values in zip(fields, predicates):
        eligible &= np.isin(columns[1][field], values)
    for vector in source[4][1:5]:
        actual = filtered(lib, handle, vector, [handles[i] for i in fields], predicates)
        expected, scores = oracle(source, vector, eligible)
        assert actual[0] == len(expected) == 10
        assert_truth(actual, expected, scores)
        assert actual[4].matched_assignments == 2 * int(eligible.sum())
        assert actual[3].stage1_scored == actual[4].matched_assignments
        assert actual[3].rerank_reads == int(eligible.sum())
        assert actual[4].directory_bytes > 0


def test_sparse_predicate_is_applied_before_bounded_pool(opened, source, columns):
    lib, handle, handles = opened
    vector = source[4][3]
    eligible = columns[1][2] == 1
    actual = filtered(lib, handle, vector, [handles[2]], [[1]], pool=20, rr=10)
    expected, scores = oracle(source, vector, eligible)
    assert actual[0] == 7
    assert_truth(actual, expected, scores)
    assert actual[4].matched_assignments == actual[3].stage1_scored == actual[3].stage2_scored == 14
    assert actual[3].rerank_reads == 7
    baseline = BASE.query(lib, handle, vector, 9, 20, rr=10)
    assert not set(baseline[1]).intersection(expected)


def test_probe_budget_is_spent_on_eligible_cells(opened, source, columns):
    lib, handle, handles = opened
    vector = source[4][0]  # The ordinary best anchor is the deliberately empty one.
    eligible = columns[1][4] == 0
    actual = filtered(lib, handle, vector, [handles[4]], [[0]], probes=1)
    expected, scores = oracle(source, vector, eligible)
    assert actual[0] == 10
    assert_truth(actual, expected, scores)
    assert actual[4].eligible_cells == 2
    assert actual[3].stage1_reads == 1
    assert actual[3].rerank_reads == int(eligible.sum())


@pytest.mark.parametrize('predicate', [[], [999], [int(MISSING)]])
def test_empty_and_unknown_values_issue_no_vector_io(opened, source, predicate):
    lib, handle, handles = opened
    actual = filtered(lib, handle, source[4][0], [handles[0]], [predicate])
    assert actual[0] == 0
    for name in ('stage1_reads', 'stage1_bytes', 'stage2_reads', 'stage2_bytes', 'rerank_reads', 'rerank_bytes'):
        assert getattr(actual[3], name) == 0
    assert actual[4].matched_assignments == actual[4].eligible_cells == 0


def test_unfiltered_and_all_pass_are_exactly_identical(opened, source):
    lib, handle, handles = opened
    for vector in source[4][:4]:
        original = BASE.query(lib, handle, vector, 9, 256, rr=64)
        for cols, predicates in (([], []), ([handles[3]], [[0]])):
            actual = filtered(lib, handle, vector, cols, predicates, pool=256, rr=64)
            assert actual[0] == original[0]
            np.testing.assert_array_equal(actual[1], original[1])
            np.testing.assert_array_equal(actual[2], original[2])
            for name in ('stage1_scored', 'stage1_reads', 'stage1_bytes', 'stage2_scored', 'stage2_bytes', 'rerank_reads'):
                assert getattr(actual[3], name) == getattr(original[3], name)
            if not cols:
                assert not any(getattr(actual[4], name) for name, _ in CategoryStats._fields_)


def test_info_and_reopen_preserve_sources(opened, source, built, columns):
    lib, handle, handles = opened
    before = BASE.hashes(built[0])
    for i, column in enumerate(handles):
        info = (C.c_uint64 * 6)()
        lib.sc_category_info(column, info)
        assert list(info[:3]) == [1536, 9, columns[2][i]]
        assert info[3] == columns[0][i].stat().st_size
        assert 32 * 9 + 16 * columns[2][i] <= info[4] < 65536
        assert info[5] in (0, 1)
    assert BASE.hashes(built[0]) == before
    assert BASE.hashes(source[0]) == source[-1]


def test_column_output_is_never_overwritten(opened, columns):
    lib, handle, _ = opened
    path = columns[0][0]
    before = path.read_bytes()
    input_path = path.with_name('input-0.u32')
    assert lib.sc_category_build(handle, os.fsencode(input_path), os.fsencode(path), 5) < 0
    assert path.read_bytes() == before


@pytest.mark.parametrize('fault', ['short', 'long', 'invalid-code', 'zero-cardinality'])
def test_invalid_import_rejected_without_published_output(opened, tmp_path, fault):
    lib, handle, _ = opened
    values = np.zeros(1536, dtype='<u4')
    cardinality = 2
    if fault == 'short':
        values = values[:-1]
    elif fault == 'long':
        values = np.append(values, np.uint32(0)).astype('<u4')
    elif fault == 'invalid-code':
        values[765] = 2
    else:
        cardinality = 0
    input_path, output_path = tmp_path / 'invalid.u32', tmp_path / 'never-published.bin'
    values.tofile(input_path)
    assert lib.sc_category_build(handle, os.fsencode(input_path), os.fsencode(output_path), cardinality) < 0
    assert not output_path.exists()


@pytest.mark.parametrize('fault', ['header', 'directory', 'payload', 'truncated'])
def test_category_corruption_fails_closed(opened, source, columns, tmp_path, fault):
    lib, handle, _ = opened
    data = bytearray(columns[0][0].read_bytes())
    if fault == 'truncated':
        data = data[:-1]
    else:
        offset = {'header': 0, 'directory': 72, 'payload': struct.unpack_from('<Q', data, 72)[0]}[fault]
        assert 0 <= offset < len(data)
        data[offset] ^= 1
    path = tmp_path / 'corrupt.bin'; path.write_bytes(data)
    column = lib.sc_category_open(handle, os.fsencode(path))
    if not column:
        return
    try:
        assert fault == 'payload', 'Header/directory corruption must be rejected at open'
        assert filtered(lib, handle, source[4][0], [column], [[0, 1, 2, 3, 4]])[0] < 0
    finally:
        lib.sc_category_close(column)


def test_column_cannot_be_used_with_another_open_index(opened, built, source):
    lib, _, handles = opened
    other = lib.sc_open(os.fsencode(built[0]), os.fsencode(source[3])); assert other
    try:
        assert filtered(lib, other, source[4][0], [handles[0]], [[1]])[0] < 0
    finally:
        lib.sc_close(other)


def test_changed_layout_identity_rejects_stale_column(opened, built, source, columns, tmp_path):
    lib, _, _ = opened
    copy = tmp_path / 'changed-index'; shutil.copytree(built[0], copy)
    data = bytearray((copy / 'meta.bin').read_bytes())
    # Change a real anchor while preserving a valid cascade metadata checksum.
    k = struct.unpack_from('<Q', data, 16)[0]
    data[96 + 32 * k] ^= 1
    lib.XXH64.argtypes = [C.c_void_p, C.c_size_t, C.c_uint64]
    lib.XXH64.restype = C.c_uint64
    buffer = C.create_string_buffer(bytes(data[:-8]))
    struct.pack_into('<Q', data, len(data)-8, lib.XXH64(buffer, len(data)-8, 0))
    (copy / 'meta.bin').write_bytes(data)
    other = lib.sc_open(os.fsencode(copy), os.fsencode(source[3])); assert other
    try:
        column = lib.sc_category_open(other, os.fsencode(columns[0][0]))
        if column:
            lib.sc_category_close(column)
        assert not column
    finally:
        lib.sc_close(other)
