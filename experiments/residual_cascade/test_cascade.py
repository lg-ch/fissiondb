"""Small correctness fixtures, not latency assertions or a large-corpus build."""
import ctypes as C
import hashlib
import importlib.util
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys

import numpy as np
import pytest


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SPEC = importlib.util.spec_from_file_location('residual_cascade_runner', HERE / 'run.py')
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def source_hashes(source):
    return {str(path.relative_to(source)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in source.rglob('*') if path.is_file()}


@pytest.fixture(scope='module')
def libraries(tmp_path_factory):
    path = tmp_path_factory.mktemp('residual-cascade-libraries')
    result = {}
    for bits in (128, 256, 384, 512):
        library_path = path / f'cascade-{bits}.so'
        MODULE.compile(library_path, bits)
        result[bits] = library_path, MODULE.library(library_path, bits)
    return result


@pytest.fixture(scope='module', params=[128, 256, 384, 512], ids=['128bits', '256bits', '384bits', '512bits'])
def built(request, tmp_path_factory, libraries):
    bits = request.param
    path = tmp_path_factory.mktemp(f'residual-cascade-{bits}')
    library_path, library = libraries[bits]
    environment = dict(os.environ, PYTHONPATH=str(ROOT / 'scripts'),
                       FISSIONDB_ANCHOR_LIBRARY=str(library_path),
                       OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1')
    create_source = r'''
from pathlib import Path
import sys
import numpy as np
from fissiondb import AnchorIndex

p = Path(sys.argv[1])
rng = np.random.default_rng(937)
x = rng.normal(size=(2048, 768)).astype('f4')
queries = np.concatenate([x[[0, 1, 1500, 2047]],
                          rng.normal(size=(12, 768)).astype('f4')])
np.save(p / 'queries.npy', queries)
with AnchorIndex.create(p / 'source', 768, cell_capacity=256,
                        max_cells=256, auto_pack_bytes=0) as index:
    for first in range(0, len(x), 128):
        index.insert_batch(x[first:first + 128], group_commit=True)
        index.flush_fission()
'''
    created = subprocess.run([sys.executable, '-c', create_source, str(path)],
                             env=environment, capture_output=True, text=True)
    assert created.returncode == 0, created.stderr + created.stdout
    source = path / 'source'
    before = source_hashes(source)
    meta = (source / 'meta.txt').read_text().split()
    output = path / 'cascade'
    output.mkdir()
    result = library.rc_build(
        os.fsencode(source / 'live/fission.state'),
        os.fsencode(source / 'live/fission.codes'), os.fsencode(output),
        int(meta[8]), int(meta[6]))
    assert result == 0
    assert source_hashes(source) == before
    return path, library, before, bits


def disk_cells(path):
    data = (path / 'meta.bin').read_bytes()
    header = struct.unpack_from('<12Q', data)
    cells = [struct.unpack_from('<QQQII', data, 96 + 32 * i)
             for i in range(header[2])]
    return header, cells


def query_cascade(library, handle, query, pool):
    ids = np.empty(10, np.uint32)
    scores = np.empty(10, np.float32)
    stats = MODULE.Stats()
    result = library.rc_query(handle, query.ctypes.data, 256, pool, 64,
                              ids.ctypes.data, scores.ctypes.data, C.byref(stats))
    return result, ids, scores, stats


def test_full_pool_matches_readonly_reference_and_preserves_source(built):
    path, library, before, bits = built
    source = path / 'source'
    meta = (source / 'meta.txt').read_text().split()
    cascade = library.rc_open(os.fsencode(path / 'cascade'),
                              os.fsencode(source / 'live/live.log'))
    reference = library.pg_reference_open(os.fsencode(source), int(meta[8]), int(meta[6]))
    assert cascade and reference
    header, cells = disk_cells(path / 'cascade')
    assert header[1] == bits
    secondary_bytes = 80 - bits // 8
    expected_read_bytes = sum(((cell[3] * secondary_bytes + 4095) // 4096) * 4096
                              for cell in cells)
    cases = [(query, None) for query in np.load(path / 'queries.npy')]
    if bits == 256:
        # Positions 85 and 170 cross the first and second 4 KiB boundaries.
        # Exhaustive scoring below must reconstruct these records from both pages.
        assert any(cell[3] >= 171 for cell in cells)
        assert 85 * 48 % 4096 + 48 > 4096
        assert 170 * 48 % 4096 + 48 > 4096
        cell_id = next(i for i, cell in enumerate(cells) if cell[3] >= 171)
        state = (source / 'live/fission.state').read_bytes()
        head = struct.unpack_from('<I', state, 128 + cell_id * 12)[0]
        with (source / 'live/fission.codes').open('rb') as records, \
                (source / 'live/live.log').open('rb') as vectors:
            for position in (85, 170):
                records.seek(head * 512 * 84 + position * 84)
                record = records.read(84)
                doc_id, offset = struct.unpack_from('<IQ', record)
                vectors.seek(offset + 80)
                query = np.frombuffer(vectors.read(4096), dtype='<f4')[:768].copy()
                assert query.shape == (768,)
                cases.append((query, doc_id))
    try:
        for query, expected_self in cases:
            result, ids, scores, stats = query_cascade(library, cascade, query, 8192)
            expected_ids = np.empty(10, np.uint32)
            expected_scores = np.empty(10, np.float32)
            expected_stats = MODULE.ReferenceStats()
            expected_result = library.pg_reference_query(
                reference, query.ctypes.data, 256, 64, expected_ids.ctypes.data,
                expected_scores.ctypes.data, C.byref(expected_stats))
            assert result == expected_result == 10
            np.testing.assert_array_equal(ids, expected_ids)
            np.testing.assert_allclose(scores, expected_scores, atol=2e-6, rtol=0)
            assert stats.stage1_scored == stats.stage2_scored == 4096
            assert expected_stats.scored == 4096
            assert stats.rerank_reads == expected_stats.rerank_reads == 64
            assert stats.stage2_reads * 4096 == stats.stage2_bytes == expected_read_bytes
            if expected_self is not None:
                assert ids[0] == expected_ids[0] == expected_self
    finally:
        library.rc_close(cascade)
        library.pg_reference_close(reference)
    assert source_hashes(source) == before


def test_small_pool_limits_stage_two_and_retains_exact_rerank(built):
    path, library, before, _ = built
    handle = library.rc_open(os.fsencode(path / 'cascade'),
                             os.fsencode(path / 'source/live/live.log'))
    assert handle
    try:
        query = np.load(path / 'queries.npy')[0]
        result, ids, scores, stats = query_cascade(library, handle, query, 128)
        assert result == 10
        assert stats.stage1_scored == 4096
        assert 0 < stats.stage2_scored <= 128
        assert stats.rerank_reads == 64
        assert len(set(map(int, ids))) == 10
        assert np.isfinite(scores).all()
        assert stats.stage1_bytes > 0 and stats.stage2_bytes > 0
    finally:
        library.rc_close(handle)
    assert source_hashes(path / 'source') == before


@pytest.mark.parametrize('filename, error', [('prefix.bin', -3), ('suffix.bin', -5)])
def test_corrupted_payload_is_rejected_without_changing_source(built, tmp_path, filename, error):
    path, library, before, _ = built
    corrupt = tmp_path / 'corrupt'
    corrupt.mkdir()
    for name in ('meta.bin', 'prefix.bin', 'suffix.bin'):
        shutil.copyfile(path / 'cascade' / name, corrupt / name)
    with (corrupt / filename).open('r+b') as target:
        byte = target.read(1)
        assert byte
        target.seek(0)
        target.write(bytes([byte[0] ^ 1]))
    # Metadata still opens; payload integrity is checked when its page is read.
    handle = library.rc_open(os.fsencode(corrupt),
                             os.fsencode(path / 'source/live/live.log'))
    assert handle
    try:
        query = np.load(path / 'queries.npy')[0]
        result, _, _, _ = query_cascade(library, handle, query, 8192)
        assert result == error
    finally:
        library.rc_close(handle)
    assert source_hashes(path / 'source') == before


def test_library_rejects_the_other_prefix_format(built, libraries):
    path, library, before, bits = built
    assert library.rc_bits() == bits
    for other_bits, (other_path, other_library) in libraries.items():
        if other_bits == bits:
            continue
        assert other_library.rc_bits() == other_bits
        with pytest.raises(ValueError, match='prefix bits'):
            MODULE.library(other_path, bits)
        unexpected = other_library.rc_open(os.fsencode(path / 'cascade'),
                                           os.fsencode(path / 'source/live/live.log'))
        if unexpected:
            other_library.rc_close(unexpected)
        assert not unexpected
    assert source_hashes(path / 'source') == before


def test_prefix_scale_validation_and_full_pool_invariance(built):
    path, library, before, bits = built
    source = path / 'source'
    meta = (source / 'meta.txt').read_text().split()
    cascade = library.rc_open(os.fsencode(path / 'cascade'),
                              os.fsencode(source / 'live/live.log'))
    reference = library.pg_reference_open(os.fsencode(source), int(meta[8]), int(meta[6]))
    assert cascade and reference
    try:
        assert library.rc_set_prefix_scale(cascade, 0) == 0
        for factor in (float('nan'), float('inf'), float('-inf'), -1):
            assert library.rc_set_prefix_scale(cascade, factor) == -1
        # Halve the prefilter contribution; exhaustive admission must still give
        # exactly the original 512-bit shortlist and the final reference result.
        assert library.rc_set_prefix_scale(cascade, 256 / bits) == 0
        query = np.load(path / 'queries.npy')[0]
        result, ids, scores, stats = query_cascade(library, cascade, query, 8192)
        expected_ids = np.empty(10, np.uint32)
        expected_scores = np.empty(10, np.float32)
        expected_stats = MODULE.ReferenceStats()
        expected_result = library.pg_reference_query(
            reference, query.ctypes.data, 256, 64, expected_ids.ctypes.data,
            expected_scores.ctypes.data, C.byref(expected_stats))
        assert result == expected_result == 10
        np.testing.assert_array_equal(ids, expected_ids)
        np.testing.assert_allclose(scores, expected_scores, atol=2e-6, rtol=0)
        assert stats.stage1_scored == stats.stage2_scored == 4096
    finally:
        library.rc_close(cascade)
        library.pg_reference_close(reference)
    assert source_hashes(source) == before


def test_full_prefix_512_minimal_pool_matches_reference(built):
    path, library, before, bits = built
    if bits != 512:
        pytest.skip('The exact 512-bit first-stage score is specific to this ablation')
    source = path / 'source'
    meta = (source / 'meta.txt').read_text().split()
    cascade = library.rc_open(os.fsencode(path / 'cascade'),
                              os.fsencode(source / 'live/live.log'))
    reference = library.pg_reference_open(os.fsencode(source), int(meta[8]), int(meta[6]))
    assert cascade and reference
    try:
        # Two assignments per document: 2*rerank=128 is sufficient when the
        # first pass already computes the complete original 512-bit score.
        for query in np.load(path / 'queries.npy'):
            result, ids, scores, stats = query_cascade(library, cascade, query, 128)
            expected_ids = np.empty(10, np.uint32)
            expected_scores = np.empty(10, np.float32)
            expected_stats = MODULE.ReferenceStats()
            expected_result = library.pg_reference_query(
                reference, query.ctypes.data, 256, 64, expected_ids.ctypes.data,
                expected_scores.ctypes.data, C.byref(expected_stats))
            assert result == expected_result == 10
            np.testing.assert_array_equal(ids, expected_ids)
            np.testing.assert_allclose(scores, expected_scores, atol=2e-6, rtol=0)
            assert stats.stage1_scored == expected_stats.scored == 4096
            assert stats.stage2_scored == 128
            assert stats.rerank_reads == expected_stats.rerank_reads == 64
    finally:
        library.rc_close(cascade)
        library.pg_reference_close(reference)
    assert source_hashes(source) == before


def test_io_scheduling_and_early_rejection_preserve_queries(built):
    path, library, before, bits = built
    handle=library.rc_open(os.fsencode(path/'cascade'),os.fsencode(path/'source/live/live.log'))
    assert handle
    try:
        for q in np.load(path/'queries.npy')[:4]:
            assert library.rc_configure_io(handle,0,32,0,0)==0
            n,ids,scores,stats=query_cascade(library,handle,q,128)
            assert n==10
            for mode,gap,early in [(0,0,1),(1,0,0),(2,0,0),(2,0,1),(2,1,1)]:
                assert library.rc_configure_io(handle,mode,32,gap,early)==0
                n2,i2,s2,st2=query_cascade(library,handle,q,128)
                assert n2==10
                np.testing.assert_array_equal(i2,ids)
                np.testing.assert_array_equal(s2,scores)
                assert st2.stage1_scored==stats.stage1_scored
                assert st2.stage2_scored==stats.stage2_scored
                assert st2.rerank_reads==stats.rerank_reads
                if gap==0: assert st2.stage2_bytes==stats.stage2_bytes
                else: assert st2.stage2_bytes>=stats.stage2_bytes
                assert st2.stage2_reads<=stats.stage2_reads
        assert library.rc_configure_io(handle,3,32,0,0)==-1
        assert library.rc_configure_io(handle,2,0,0,0)==-1
        assert library.rc_configure_io(handle,2,32,32,0)==-1
    finally: library.rc_close(handle)
    assert source_hashes(path/'source')==before
