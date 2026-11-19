"""Bounded categorical IO and rejection paths, on disposable frozen fixtures."""
import ctypes as C
import importlib.util
import os
from pathlib import Path
import shutil
import struct

import numpy as np
import pytest

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location('category_io_fixture', HERE / 'test_static_categories.py')
CAT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CAT)
BASE = CAT.BASE
libraries, source, built = CAT.libraries, CAT.source, CAT.built
columns, opened = CAT.columns, CAT.opened


def test_direct_metadata_payload_matches_buffered(opened, source, columns, monkeypatch):
    lib, handle, normal = opened
    monkeypatch.setenv('FISSIONDB_CATEGORY_DIRECT', '1')
    monkeypatch.delenv('FISSIONDB_CATEGORY_BUFFERED', raising=False)
    direct = [lib.sc_category_open(handle, os.fsencode(p)) for p in columns[0][:2]]
    assert all(direct)
    try:
        for column in direct:
            info = (C.c_uint64 * 6)()
            assert lib.sc_category_info(column, info) == 0
            assert info[5] == 1
        for vector in source[4][:3]:
            expected = CAT.filtered(lib, handle, vector, normal[:2], [[1, 3], [0, 2]])
            actual = CAT.filtered(lib, handle, vector, direct, [[1, 3], [0, 2]])
            assert actual[0] == expected[0] == 10
            np.testing.assert_array_equal(actual[1], expected[1])
            np.testing.assert_array_equal(actual[2], expected[2])
            for field in ('stage1_reads', 'stage1_bytes', 'stage1_scored', 'stage2_reads',
                          'stage2_bytes', 'stage2_scored', 'rerank_reads', 'rerank_bytes'):
                assert getattr(actual[3], field) == getattr(expected[3], field)
            assert actual[4].matched_assignments == expected[4].matched_assignments
            assert actual[4].metadata_bytes >= expected[4].metadata_bytes
    finally:
        for column in direct:
            if column:
                lib.sc_category_close(column)


@pytest.mark.parametrize('fault', ['too-many-fields', 'too-many-values', 'null-columns',
                                   'null-values', 'null-lengths', 'null-column'])
def test_invalid_filter_arguments_fail_without_io(opened, source, fault):
    lib, handle, handles = opened
    nfields = 1
    cols = (C.c_void_p * 9)(*[handles[0]] * 9)
    vals = (C.c_uint32 * 1)(1)
    lengths = (C.c_uint32 * 9)(*[1] * 9)
    if fault == 'too-many-fields':
        nfields = 9
    elif fault == 'too-many-values':
        lengths[0] = 65537
    elif fault == 'null-columns':
        cols = None
    elif fault == 'null-values':
        vals = None
    elif fault == 'null-lengths':
        lengths = None
    elif fault == 'null-column':
        cols[0] = None
    ids, scores = np.zeros(10, 'u4'), np.zeros(10, 'f4')
    stats, cats = BASE.RUN.Stats(), CAT.CategoryStats()
    result = lib.sc_query_filtered(handle, source[4][0].ctypes.data, 9, 8192, 1536,
                                   cols, vals, lengths, nfields, ids.ctypes.data,
                                   scores.ctypes.data, C.byref(stats), C.byref(cats))
    assert result < 0
    assert stats.stage1_reads == stats.stage2_reads == stats.rerank_reads == 0
    # A rejected argument must not invalidate an otherwise healthy query queue.
    assert CAT.filtered(lib, handle, source[4][0], handles[:1], [[1]])[0] == 10


@pytest.mark.parametrize('cardinality', [1, 17, 257, 1000000])
def test_packed_width_extremes_and_self_intersection(opened, source, tmp_path, cardinality):
    lib, handle, _ = opened
    ids = np.arange(1536, dtype=np.uint32)
    values = (ids * np.uint32(7919)) % cardinality
    values[::13] = CAT.MISSING
    path, destination = tmp_path / 'width.u32', tmp_path / 'width.bin'
    values.astype('<u4').tofile(path)
    assert lib.sc_category_build(handle, os.fsencode(path), os.fsencode(destination), cardinality) == 0
    column = lib.sc_category_open(handle, os.fsencode(destination)); assert column
    # Include high values at 20 bits, as well as sparse/default encodings.
    selected = np.unique(values[1:60:3]).tolist()
    selected = [int(v) for v in selected if v != int(CAT.MISSING)]
    try:
        actual = CAT.filtered(lib, handle, source[4][1], [column, column], [selected, selected])
        expected, scores = CAT.oracle(source, source[4][1], np.isin(values, selected))
        assert actual[0] == len(expected)
        CAT.assert_truth(actual, expected, scores)
    finally:
        lib.sc_category_close(column)


def test_metadata_corruption_drains_prefetched_vector_batch(libraries, source, tmp_path):
    # 130 nonempty cells force multiple 64-read batches. Corrupt every cell's
    # metadata payload, so the first checked batch fails with the next vector
    # batch already submitted. Closing that failed query must be safe.
    lib = CAT.category_bind(libraries[256])
    index, residual, cascade = (tmp_path / name for name in ('index', 'residual', 'cascade'))
    for directory in (index, residual, cascade):
        directory.mkdir()
    n, dim, k = 1536, 1024, 130
    rng = np.random.default_rng(99117)
    anchors = rng.normal(size=(k, dim)).astype('f4')
    anchors /= np.linalg.norm(anchors, axis=1, keepdims=True)
    (index / 'meta.txt').write_text(f'{k} {dim} 2 1 0.2 {n} 52 {dim} {dim}\n')
    anchors.tofile(index / 'anchors.bin')
    np.ones(dim, '<f4').tofile(index / 'scale.bin')
    offsets = [0]
    with (index / 'blocks.bin').open('wb') as stream:
        for cell in range(k):
            matches = [doc for doc in range(n) if cell in (doc % k, (doc + 1) % k)]
            for doc in matches:
                stream.write(struct.pack('<I', doc) + bytes(128))
            offsets.append(offsets[-1] + 132 * len(matches))
    np.asarray(offsets, '<u8').tofile(index / 'offs.bin')
    native = lib.anchor_index_open(os.fsencode(index), os.fsencode(source[3]), 1); assert native
    try:
        assert lib.anchor_index_build_residual(native, os.fsencode(residual)) == 0
    finally:
        lib.anchor_index_close(native)
    assert lib.sc_build(os.fsencode(index), os.fsencode(residual), os.fsencode(source[3]), os.fsencode(cascade)) == 0
    handle = lib.sc_open(os.fsencode(cascade), os.fsencode(source[3])); assert handle
    column = None
    try:
        values, column_path = tmp_path / 'constant.u32', tmp_path / 'damaged.bin'
        np.zeros(n, dtype='<u4').tofile(values)
        assert lib.sc_category_build(handle, os.fsencode(values), os.fsencode(column_path), 1) == 0
        data = bytearray(column_path.read_bytes())
        for cell in range(k):
            offset = struct.unpack_from('<Q', data, 72 + 32 * cell)[0]
            data[offset] ^= 1
        column_path.write_bytes(data)
        column = lib.sc_category_open(handle, os.fsencode(column_path)); assert column
        actual = CAT.filtered(lib, handle, source[4][1], [column], [[0]], probes=k)
        assert actual[0] == -6
        # The existing cascade abort contract closes the vector ring when an
        # error interrupts prefetched IO; caller must close/reopen the handle.
        assert BASE.query(lib, handle, source[4][1], k, 8192, rr=1536)[0] < 0
    finally:
        if column:
            lib.sc_category_close(column)
        lib.sc_close(handle)
