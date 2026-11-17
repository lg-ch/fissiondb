"""Small frozen-index fixtures: exact static semantics, never the MS MARCO build."""
import ctypes as C
import hashlib
import importlib.util
import os
from pathlib import Path
import platform
import shutil
import struct
import subprocess

import numpy as np
import pytest

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location('cascade_runner', HERE / 'run.py')
RUN = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RUN)


def bind(path):
    lib = C.CDLL(str(path))
    lib.sc_bits.restype = C.c_uint32
    lib.sc_build.argtypes = [C.c_char_p] * 4
    lib.sc_build.restype = C.c_int
    lib.sc_open.argtypes = [C.c_char_p] * 2
    lib.sc_open.restype = C.c_void_p
    lib.sc_close.argtypes = [C.c_void_p]
    lib.sc_query.argtypes = [C.c_void_p, C.c_void_p] + [C.c_uint32] * 3 + [C.c_void_p, C.c_void_p, C.POINTER(RUN.Stats)]
    lib.sc_query.restype = C.c_int
    lib.rc_configure_io.argtypes = [C.c_void_p] + [C.c_uint32] * 4
    lib.rc_configure_io.restype = C.c_int
    lib.sc_reference_open.argtypes = [C.c_char_p] * 3
    lib.sc_reference_open.restype = C.c_void_p
    lib.sc_reference_close.argtypes = [C.c_void_p]
    lib.sc_reference_prepare.argtypes = [C.c_void_p, C.c_uint32, C.c_uint32]
    lib.sc_reference_prepare.restype = C.c_int
    lib.sc_reference_query.argtypes = [C.c_void_p, C.c_void_p] + [C.c_uint32] * 2 + [C.c_void_p, C.c_void_p, C.POINTER(RUN.Stats)]
    lib.sc_reference_query.restype = C.c_int
    lib.anchor_index_open.argtypes = [C.c_char_p, C.c_char_p, C.c_int]
    lib.anchor_index_open.restype = C.c_void_p
    lib.anchor_index_build_residual.argtypes = [C.c_void_p, C.c_char_p]
    lib.anchor_index_build_residual.restype = C.c_int
    lib.anchor_index_close.argtypes = [C.c_void_p]
    return lib


def hashes(source):
    return {str(p.relative_to(source)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in source.rglob('*') if p.is_file()}


@pytest.fixture(scope='module')
def libraries(tmp_path_factory):
    directory = tmp_path_factory.mktemp('static-cascade-libraries')
    flags = ['-march=armv8.2-a+dotprod+fp16'] if platform.machine() == 'aarch64' else ['-march=x86-64']
    result = {}
    for bits in (256, 512):
        path = directory / f'static{bits}.so'
        subprocess.run(['cc', '-O3', *flags, f'-DRC_BITS={bits}', '-Wall', '-Wextra',
                        '-Wno-unused-parameter', '-Wno-misleading-indentation', '-std=c11',
                        '-fopenmp', '-shared', '-fPIC', str(HERE / 'static_cascade.c'),
                        str(HERE.parent / 'page_graph/readonly_live.c'), '-o', str(path),
                        '-lm', '-fopenmp', '-luring', '-lroaring', '-lxxhash', '-lpthread', '-lcurl'], check=True)
        result[bits] = bind(path)
    return result


@pytest.fixture(scope='module')
def source(tmp_path_factory, libraries):
    root = tmp_path_factory.mktemp('static-cascade-source')
    index, residual, base = root / 'index', root / 'residual', root / 'base.f16bin'
    index.mkdir(); residual.mkdir()
    n, dim, k, seed = 1536, 1024, 9, 52
    rng = np.random.default_rng(90471)
    vectors = rng.normal(size=(n, dim)).astype('f4')
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
    anchors = rng.normal(size=(k, dim)).astype('f4')
    anchors /= np.linalg.norm(anchors, axis=1, keepdims=True)
    with base.open('wb') as f:
        f.write(struct.pack('<II', n, dim)); f.write(vectors.astype('<f2').tobytes())
    (index / 'meta.txt').write_text(f'{k} {dim} 2 1 0.2 {n} {seed} {dim} {dim}\n')
    anchors.astype('<f4').tofile(index / 'anchors.bin')
    np.ones(dim, '<f4').tofile(index / 'scale.bin')
    offsets = [0]
    with (index / 'blocks.bin').open('wb') as f:
        for cell in range(k):
            # Last anchor is empty, and can still rank first for its own query.
            ids = [i for i in range(n) if cell < k-1 and cell in (i % (k-1), (i+1) % (k-1))]
            for i in ids:
                f.write(struct.pack('<I', i)); f.write(bytes(128))
            offsets.append(offsets[-1] + len(ids) * 132)
    np.asarray(offsets, '<u8').tofile(index / 'offs.bin')
    lib = libraries[256]
    handle = lib.anchor_index_open(os.fsencode(index), os.fsencode(base), 1)
    assert handle
    try:
        assert lib.anchor_index_build_residual(handle, os.fsencode(residual)) == 0
    finally:
        lib.anchor_index_close(handle)
    queries = np.concatenate([anchors[[-1]], vectors[[0, 1, 900]], rng.normal(size=(8, dim)).astype('f4')])
    return root, index, residual, base, queries, hashes(root)


@pytest.fixture(scope='module', params=[256, 512])
def built(request, tmp_path_factory, source, libraries):
    root, index, residual, base, queries, before = source
    bits = request.param; lib = libraries[bits]
    out = tmp_path_factory.mktemp(f'static-cascade-{bits}')
    assert lib.sc_build(*(os.fsencode(p) for p in (index, residual, base, out))) == 0
    assert hashes(root) == before
    return out, lib, bits


def query(lib, handle, vector, probes, pool, rr=64, reference=False):
    ids = np.empty(10, np.uint32); scores = np.empty(10, np.float32); stats = RUN.Stats()
    if reference:
        rc = lib.sc_reference_query(handle, vector.ctypes.data, probes, rr,
                                    ids.ctypes.data, scores.ctypes.data, C.byref(stats))
    else:
        rc = lib.sc_query(handle, vector.ctypes.data, probes, pool, rr,
                         ids.ctypes.data, scores.ctypes.data, C.byref(stats))
    return rc, ids, scores, stats


@pytest.mark.parametrize('probes', [3, 9])
def test_full_pool_matches_native_with_empty_cell_and_readonly_source(built, source, probes):
    out, lib, bits = built
    root, index, residual, base, queries, before = source
    reference = lib.sc_reference_open(*(os.fsencode(p) for p in (index, residual, base)))
    handle = lib.sc_open(os.fsencode(out), os.fsencode(base))
    assert reference and handle
    try:
        assert lib.sc_reference_prepare(reference, probes, 64) == 0
        assert lib.rc_configure_io(handle, 2, 32, 0, 1) == 0
        for vector in queries:
            rc, ids, scores, stats = query(lib, handle, vector, probes, 8192)
            n, expected, values, native = query(lib, reference, vector, probes, 0, reference=True)
            assert rc == n == 10
            np.testing.assert_array_equal(ids, expected)
            np.testing.assert_array_equal(scores, values)
            assert stats.stage1_scored == native.stage1_scored == stats.stage2_scored
            assert stats.stage1_reads == native.stage1_reads
            assert stats.rerank_reads == native.rerank_reads == 64
            if probes == 9:
                assert stats.stage1_scored == 2 * 1536
                assert stats.stage1_reads == 8  # the ninth routed anchor is empty
    finally:
        lib.sc_close(handle); lib.sc_reference_close(reference)
    assert hashes(root) == before


def test_full512_shortlist_and_original_f16_scores(built, source):
    out, lib, bits = built
    if bits != 512:
        pytest.skip('Exact first-stage ablation only at 512 bits')
    root, index, residual, base, queries, before = source
    reference = lib.sc_reference_open(*(os.fsencode(p) for p in (index, residual, base)))
    handle = lib.sc_open(os.fsencode(out), os.fsencode(base))
    assert handle and reference
    try:
        assert lib.sc_reference_prepare(reference, 9, 64) == 0
        for vector in queries:
            rc, ids, scores, stats = query(lib, handle, vector, 9, 128)
            n, expected, values, _ = query(lib, reference, vector, 9, 0, reference=True)
            assert rc == n == 10
            np.testing.assert_array_equal(ids, expected)
            np.testing.assert_array_equal(scores, values)
            assert stats.stage2_scored == 128
    finally:
        lib.sc_close(handle); lib.sc_reference_close(reference)


@pytest.mark.parametrize('mode', [0, 1, 2])
def test_io_scheduling_identity(built, source, mode):
    out, lib, bits = built
    base, vector = source[3], source[4][0]
    handle = lib.sc_open(os.fsencode(out), os.fsencode(base)); assert handle
    try:
        baseline = query(lib, handle, vector, 9, 256)
        assert lib.rc_configure_io(handle, mode, 32, 0, 1) == 0
        result = query(lib, handle, vector, 9, 256)
        assert baseline[0] == result[0] == 10
        np.testing.assert_array_equal(result[1], baseline[1]); np.testing.assert_array_equal(result[2], baseline[2])
        assert result[3].stage2_bytes == baseline[3].stage2_bytes
    finally:
        lib.sc_close(handle)


@pytest.mark.parametrize('filename', ['prefix.bin', 'suffix.bin', 'meta.bin'])
def test_corruption_rejected(built, source, tmp_path, filename):
    out, lib, _ = built
    copy = tmp_path / 'corrupt'; shutil.copytree(out, copy)
    with (copy / filename).open('r+b') as f:
        value = f.read(1); f.seek(0); f.write(bytes([value[0] ^ 1]))
    handle = lib.sc_open(os.fsencode(copy), os.fsencode(source[3]))
    if filename == 'meta.bin':
        assert not handle
    else:
        assert handle
        try:
            assert query(lib, handle, source[4][0], 9, 8192)[0] < 0
        finally:
            lib.sc_close(handle)


def test_rejects_other_bits_and_other_base_inode(built, source, libraries, tmp_path):
    out, lib, bits = built
    other = libraries[768-bits]
    assert not other.sc_open(os.fsencode(out), os.fsencode(source[3]))
    copied_base = tmp_path / 'base.f16bin'; shutil.copyfile(source[3], copied_base)
    assert not lib.sc_open(os.fsencode(out), os.fsencode(copied_base))


def test_output_not_overwritten_and_reference_requires_prepare(built, source):
    out, lib, _ = built
    root, index, residual, base, queries, before = source
    output_before = hashes(out)
    assert lib.sc_build(*(os.fsencode(p) for p in (index, residual, base, out))) < 0
    assert hashes(out) == output_before
    reference = lib.sc_reference_open(*(os.fsencode(p) for p in (index, residual, base)))
    assert reference
    try:
        assert query(lib, reference, queries[0], 9, 0, reference=True)[0] < 0
        assert lib.sc_reference_prepare(reference, 9, 64) == 0
        assert query(lib, reference, queries[0], 3, 0, reference=True)[0] < 0
    finally:
        lib.sc_reference_close(reference)
    assert hashes(root) == before


def test_empty_zero_anchor_needs_no_weights(built, source, tmp_path):
    out, lib, _ = built
    copy = tmp_path / 'zero-empty'; shutil.copytree(out, copy)
    data = bytearray((copy / 'meta.bin').read_bytes())
    k = struct.unpack_from('<Q', data, 16)[0]
    assert struct.unpack_from('<I', data, 96 + (k-1)*32 + 24)[0] == 0
    at = 96 + k*32 + (k-1)*1024
    data[at:at+1024] = bytes(1024)
    lib.XXH64.argtypes = [C.c_void_p, C.c_size_t, C.c_uint64]
    lib.XXH64.restype = C.c_uint64
    buf = C.create_string_buffer(bytes(data[:-8]))
    struct.pack_into('<Q', data, len(data)-8, lib.XXH64(buf, len(data)-8, 0))
    (copy / 'meta.bin').write_bytes(data)
    handle = lib.sc_open(os.fsencode(copy), os.fsencode(source[3])); assert handle
    original = lib.sc_open(os.fsencode(out), os.fsencode(source[3])); assert original
    try:
        actual = query(lib, handle, source[4][0], 9, 8192)
        expected = query(lib, original, source[4][0], 9, 8192)
        assert actual[0] == expected[0] == 10
        np.testing.assert_array_equal(actual[1], expected[1]); np.testing.assert_array_equal(actual[2], expected[2])
    finally:
        lib.sc_close(handle); lib.sc_close(original)


def test_cli_copy_build_and_query(source, libraries, tmp_path):
    import json
    import sys
    root, index, residual, base, queries, before = source
    raw = np.fromfile(base, dtype='<f2', offset=8).reshape(-1, 1024).astype('f4')
    unit = queries / np.linalg.norm(queries, axis=1, keepdims=True)
    gt = np.argsort(-(unit @ raw.T), axis=1)[:, :10].astype('u4')
    workload = tmp_path / 'workload.npz'
    np.savez(workload, queries=queries, ids=gt,
             partitions=np.array(['calibration']*6 + ['validation']*6))
    script = str(HERE / 'static_run.py')
    cpu = 17 if 17 in os.sched_getaffinity(0) else min(os.sched_getaffinity(0))
    common = ['--index', str(index), '--base', str(base), '--cpu', str(cpu),
              '--workload', str(workload), '--bits', '512', '--library', libraries[512]._name,
              '--count', '6', '--probes', '9', '--rerank', '64', '--pools', '128']
    fresh, split, results = tmp_path / 'fresh', tmp_path / 'split', tmp_path / 'results'
    def run(phase, *args):
        done = subprocess.run([sys.executable, script, phase, *common, *args], capture_output=True, text=True)
        assert done.returncode == 0, done.stdout + done.stderr
    run('copy-native', '--residual', str(residual), '--output', str(fresh))
    run('build', '--residual', str(residual), '--output', str(split))
    run('query', '--residual', str(residual), '--output', str(results), '--mode', 'native', '--name', 'original')
    run('query', '--residual', str(fresh), '--output', str(results), '--mode', 'native', '--name', 'fresh')
    run('query', '--residual', str(residual), '--output', str(results), '--mode', 'cascade', '--name', 'cascade', '--data', str(split), '--early-reject')
    rows = {name: [json.loads(line) for line in (results / (name+'.jsonl')).read_text().splitlines()]
            for name in ('original', 'fresh', 'cascade')}
    for baseline, copied, cascade in zip(rows['original'], rows['fresh'], rows['cascade']):
        assert baseline['query'] == copied['query'] == cascade['query']
        assert baseline['ids'] == copied['ids'] == cascade['ids']
        assert baseline['scores'] == copied['scores'] == cascade['scores']
        assert baseline['stats']['stage1_scored'] == cascade['stats']['stage1_scored']
    assert hashes(root) == before
