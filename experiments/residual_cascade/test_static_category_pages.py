"""Exact filtered results with sparse prefix reads, using only tiny synthetic data.

The expanded fixture retains real encoded records and their original document
IDs, but repeats them across 129 cells to exercise IO windows and buffer swaps.
It is an IO/correctness fixture, not a recall or latency benchmark.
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
SPEC = importlib.util.spec_from_file_location('category_page_fixture', HERE / 'test_static_categories.py')
CAT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CAT)
BASE = CAT.BASE
libraries, source, built = BASE.libraries, BASE.source, BASE.built
XXH = C.CDLL('libxxhash.so.0')
XXH.XXH64.argtypes = [C.c_void_p, C.c_size_t, C.c_uint64]
XXH.XXH64.restype = C.c_uint64


def digest(data, seed=0):
    return XXH.XXH64(data, len(data), seed)


def bind(lib):
    CAT.category_bind(lib)
    lib.sc_prefix_pages_build.argtypes = [C.c_void_p, C.c_char_p]
    lib.sc_prefix_pages_build.restype = C.c_int
    lib.sc_prefix_pages_open.argtypes = [C.c_void_p, C.c_char_p]
    lib.sc_prefix_pages_open.restype = C.c_void_p
    lib.sc_prefix_pages_close.argtypes = [C.c_void_p]
    lib.sc_prefix_pages_close.restype = None
    lib.sc_query_filtered_paged.argtypes = lib.sc_query_filtered.argtypes + [C.c_void_p]
    lib.sc_query_filtered_paged.restype = C.c_int
    return lib


def query(lib, index, vector, columns, predicates, pages=None, *, probes=130, pool=400, rr=100):
    cols = (C.c_void_p * len(columns))(*columns)
    flat = [v for values in predicates for v in values]
    vals = (C.c_uint32 * len(flat))(*flat)
    lens = (C.c_uint32 * len(predicates))(*(len(v) for v in predicates))
    ids = np.full(10, CAT.MISSING, np.uint32)
    scores = np.full(10, np.nan, np.float32)
    stats, cats = BASE.RUN.Stats(), CAT.CategoryStats()
    args = (index, vector.ctypes.data, probes, pool, rr, cols, vals, lens,
            len(columns), ids.ctypes.data, scores.ctypes.data, C.byref(stats), C.byref(cats))
    rc = lib.sc_query_filtered(*args) if pages is None else lib.sc_query_filtered_paged(*args, pages)
    return rc, ids[:max(rc, 0)].copy(), scores[:max(rc, 0)].copy(), stats, cats


def same_results(dense, sparse):
    assert dense[0] == sparse[0] >= 0
    np.testing.assert_array_equal(dense[1], sparse[1])
    np.testing.assert_array_equal(dense[2], sparse[2])
    for name in ('stage1_scored', 'stage2_scored', 'stage2_reads', 'stage2_bytes', 'rerank_reads', 'rerank_bytes'):
        assert getattr(dense[3], name) == getattr(sparse[3], name), name
    for name in ('eligible_cells', 'matched_assignments', 'decoded_assignments', 'metadata_reads', 'metadata_bytes'):
        assert getattr(dense[4], name) == getattr(sparse[4], name), name


@pytest.fixture(scope='module')
def expanded(built, source, tmp_path_factory):
    original, lib, bits = built
    bind(lib)
    out = tmp_path_factory.mktemp(f'category-pages-{bits}')
    meta = (original / 'meta.bin').read_bytes()
    words = list(struct.unpack_from('<12Q', meta))
    k0 = words[2]
    p0, s0, _, count, _ = struct.unpack_from('<QQQII', meta, 96)
    stride, tailstride = 4 + bits // 8, 80 - bits // 8
    prefix = (original / 'prefix.bin').read_bytes()[p0:p0 + count * stride]
    suffix = (original / 'suffix.bin').read_bytes()[s0:s0 + count * tailstride]
    records = {struct.unpack_from('<I', suffix, i * tailstride + 8)[0]:
               (prefix[i * stride:(i + 1) * stride], suffix[i * tailstride:(i + 1) * tailstride])
               for i in range(count)}
    assert all(doc in records for doc in (0, 7, 8, 15))
    ordinary = [doc for doc in records if doc not in (0, 7, 8, 15)]
    slots, cells = 1536, 129
    crossing = next(i for i in range(slots) if i * stride // 4096 != ((i + 1) * stride - 1) // 4096)
    entries, hashes, pbytes, sbytes = [], [], bytearray(), bytearray()
    for cell in range(cells):
        ids = [0 if cell % 4 == 0 else ordinary[i % len(ordinary)] for i in range(slots)]
        ids[15], ids[crossing], ids[700], ids[1300] = 7, 0, 15, 8
        pdata = b''.join(records[doc][0] for doc in ids)
        sdata = b''.join(records[doc][1] for doc in ids)
        entries.append(struct.pack('<QQQII', len(pbytes), len(sbytes), digest(pdata, cell), slots, 0))
        pdata += bytes((-len(pdata)) % 4096)
        sdata += bytes((-len(sdata)) % 4096)
        for offset in range(0, len(sdata), 4096):
            hashes.append(digest(sdata[offset:offset + 4096], (len(sbytes) + offset) // 4096))
        pbytes += pdata
        sbytes += sdata
    entries.append(struct.pack('<QQQII', len(pbytes), len(sbytes), 0, 0, 0))
    words[2], words[7], words[8] = cells + 1, len(pbytes), len(sbytes)
    anchor = meta[96 + k0 * 32:96 + k0 * 32 + 1024]
    payload = (struct.pack('<12Q', *words) + b''.join(entries) + anchor * (cells + 1)
               + struct.pack('<f', 1) * (cells + 1) + np.asarray(hashes, '<u8').tobytes())
    (out / 'meta.bin').write_bytes(payload + struct.pack('<Q', digest(payload)))
    (out / 'prefix.bin').write_bytes(pbytes)
    (out / 'suffix.bin').write_bytes(sbytes)
    index = lib.sc_open(os.fsencode(out), os.fsencode(source[3])); assert index
    first = np.zeros(1536, dtype='<u4')
    first[[0, 7, 8, 15]] = [1, 2, 3, CAT.MISSING]
    second = np.zeros(1536, dtype='<u4'); second[7] = 1
    all_pass = np.zeros(1536, dtype='<u4')
    try:
        paths = []
        for field, (values, cardinality) in enumerate(((first, 4), (second, 2), (all_pass, 1))):
            raw, path = out / f'input-{field}.u32', out / f'category-{field}.bin'
            values.tofile(raw)
            assert lib.sc_category_build(index, os.fsencode(raw), os.fsencode(path), cardinality) == 0
            paths.append(path)
        pages_path = out / 'prefix-pages.bin'
        assert lib.sc_prefix_pages_build(index, os.fsencode(pages_path)) == 0
    finally:
        lib.sc_close(index)
    return out, lib, bits, paths, pages_path, crossing, slots, cells


@pytest.fixture
def opened(expanded, source):
    out, lib, _, paths, pages_path, *_ = expanded
    index = lib.sc_open(os.fsencode(out), os.fsencode(source[3])); assert index
    pages = lib.sc_prefix_pages_open(index, os.fsencode(pages_path)); assert pages
    columns = []
    try:
        for path in paths:
            column = lib.sc_category_open(index, os.fsencode(path)); assert column
            columns.append(column)
        yield lib, index, columns, pages
    finally:
        for column in columns:
            lib.sc_category_close(column)
        lib.sc_prefix_pages_close(pages)
        lib.sc_close(index)


@pytest.mark.parametrize('fields,predicates,pool,rr', [
    ([0], [[1]], 20, 10),                    # boundary record; mixed dense/sparse
    ([0], [[2, 3]], 400, 100),               # two sparse runs per cell; >64 requests
    ([0], [[1, 1, 2, 999]], 80, 20),         # IN, repeated and unknown values
    ([0, 1], [[1, 2, 3], [1]], 80, 20),     # AND
    ([0], [[0, 1, 2, 3]], 400, 100),         # dense fallback; missing value excluded
    ([2], [[0]], 400, 100),                 # all-pass dense fallback
    ([], [], 400, 100),                     # original unfiltered dispatch
    ([0], [[]], 20, 10),                    # no eligible cells
    ([0], [[999]], 20, 10),
    ([0], [[int(CAT.MISSING)]], 20, 10),
    ([0, 1], [[1], [1]], 20, 10),           # every cell eligible, no matching slots
])
def test_paged_results_and_candidate_counts_equal_dense(opened, source, fields, predicates, pool, rr):
    lib, index, columns, pages = opened
    cols = [columns[i] for i in fields]
    for vector in source[4][1:3]:
        dense = query(lib, index, vector, cols, predicates, pool=pool, rr=rr)
        sparse = query(lib, index, vector, cols, predicates, pages, pool=pool, rr=rr)
        same_results(dense, sparse)
        assert sparse[3].stage1_bytes <= dense[3].stage1_bytes
        if fields == [0] and predicates == [[2, 3]]:
            assert sparse[3].stage1_bytes == 129 * 2 * 4096
            assert sparse[3].stage1_reads == 129 * 2 > 64
        if fields == [0, 1] and predicates == [[1], [1]]:
            assert sparse[4].eligible_cells == 129
            assert sparse[4].decoded_assignments == 129 * 1536
            assert sparse[4].matched_assignments == sparse[3].stage1_bytes == sparse[3].stage1_reads == 0


def test_sparse_boundary_reads_both_pages_and_dense_fallback(opened, expanded, source):
    lib, index, columns, pages = opened
    _, _, bits, *rest = expanded
    sparse = query(lib, index, source[4][1], [columns[0]], [[1]], pages, pool=20, rr=10)
    dense = query(lib, index, source[4][1], [columns[0]], [[1]], pool=20, rr=10)
    same_results(dense, sparse)
    cell_pages = (1536 * (4 + bits // 8) + 4095) // 4096
    dense_cells, sparse_cells = 33, 96
    assert sparse[3].stage1_bytes == (dense_cells * cell_pages + sparse_cells * 2) * 4096
    assert sparse[3].stage1_reads == 129  # the two boundary pages coalesce
    assert sparse[3].stage1_bytes < dense[3].stage1_bytes


def test_wrong_page_owner_rejected(opened, expanded, source):
    lib, _, _, pages = opened
    out = expanded[0]
    other = lib.sc_open(os.fsencode(out), os.fsencode(source[3])); assert other
    column = lib.sc_category_open(other, os.fsencode(expanded[3][0])); assert column
    try:
        assert query(lib, other, source[4][1], [column], [[2]], pages)[0] < 0
    finally:
        lib.sc_category_close(column)
        lib.sc_close(other)


@pytest.mark.parametrize('fault', ['read-page', 'boundary-second-page', 'unread-page'])
def test_page_corruption_and_scope_with_next_batch_prefetched(expanded, source, tmp_path, fault):
    original, lib, bits, _, _, crossing, slots, cells = expanded
    out = tmp_path / 'private-cascade'; shutil.copytree(original, out)
    (out / 'prefix-pages.bin').unlink()
    index = lib.sc_open(os.fsencode(out), os.fsencode(source[3])); assert index
    pages_path = out / 'prefix-pages.bin'
    assert lib.sc_prefix_pages_build(index, os.fsencode(pages_path)) == 0
    pages = lib.sc_prefix_pages_open(index, os.fsencode(pages_path)); assert pages
    column = lib.sc_category_open(index, os.fsencode(out / 'category-0.bin')); assert column
    predicate = [[1]] if fault == 'boundary-second-page' else [[2, 3]]
    before = query(lib, index, source[4][1], [column], predicate, pages)
    assert before[0] >= 0
    stride = 4 + bits // 8
    cellbytes = ((slots * stride + 4095) // 4096) * 4096
    page = 1 if fault == 'boundary-second-page' else (7 if fault == 'unread-page' else 0)
    try:
        with (out / 'prefix.bin').open('r+b') as stream:
            for cell in range(cells):
                position = cell * cellbytes + page * 4096
                stream.seek(position); byte = stream.read(1)
                stream.seek(position); stream.write(bytes([byte[0] ^ 1]))
            stream.flush(); os.fsync(stream.fileno())
        after = query(lib, index, source[4][1], [column], predicate, pages)
        if fault == 'unread-page':
            # Sparse validation deliberately covers read pages only. A full-cell
            # scan must still detect corruption in an unvisited page.
            same_results(before, after)
            assert query(lib, index, source[4][1], [column], predicate)[0] < 0
        else:
            assert after[0] < 0
            # Failure occurs with a next batch queued; the ring is drained and
            # disabled before its buffers are released.
            assert query(lib, index, source[4][1], [column], predicate, pages)[0] == -1
    finally:
        lib.sc_category_close(column)
        lib.sc_prefix_pages_close(pages)
        lib.sc_close(index)


@pytest.mark.parametrize('fault', ['suffix', 'base'])
@pytest.mark.parametrize('suffix_mode', [0, 2])
@pytest.mark.parametrize('paged', [False, True])
def test_late_io_failure_returns_error_not_zero(expanded, source, tmp_path, fault, suffix_mode, paged):
    """A successful earlier stage must not turn a later IO failure into 0 hits."""
    original, lib, *_ = expanded
    out = tmp_path / 'private-cascade'; shutil.copytree(original, out)
    base = tmp_path / 'private-base.f16bin'; shutil.copyfile(source[3], base)
    # Rebind only this private fixture to its private base inode. Category and
    # page sidecars are rebuilt because the immutable metadata fingerprint changes.
    meta = bytearray((out / 'meta.bin').read_bytes())
    stat = base.stat()
    struct.pack_into('<QQQ', meta, 9 * 8, stat.st_size, stat.st_dev, stat.st_ino)
    struct.pack_into('<Q', meta, len(meta) - 8, digest(bytes(meta[:-8])))
    (out / 'meta.bin').write_bytes(meta)
    pages_path, column_path = out / 'prefix-pages.bin', out / 'category-0.bin'
    pages_path.unlink(); column_path.unlink()
    index = lib.sc_open(os.fsencode(out), os.fsencode(base)); assert index
    assert lib.rc_configure_io(index, suffix_mode, 32, 0, 1) == 0
    column = pages = None
    try:
        assert lib.sc_category_build(index, os.fsencode(out / 'input-0.u32'), os.fsencode(column_path), 4) == 0
        column = lib.sc_category_open(index, os.fsencode(column_path)); assert column
        if paged:
            assert lib.sc_prefix_pages_build(index, os.fsencode(pages_path)) == 0
            pages = lib.sc_prefix_pages_open(index, os.fsencode(pages_path)); assert pages
        before = query(lib, index, source[4][1], [column], [[2, 3]], pages)
        assert before[0] > 0
        broken = out / 'suffix.bin' if fault == 'suffix' else base
        with broken.open('r+b') as stream:
            stream.truncate(0); stream.flush(); os.fsync(stream.fileno())
        after = query(lib, index, source[4][1], [column], [[2, 3]], pages)
        assert after[0] < 0
    finally:
        if column:
            lib.sc_category_close(column)
        if pages:
            lib.sc_prefix_pages_close(pages)
        lib.sc_close(index)
