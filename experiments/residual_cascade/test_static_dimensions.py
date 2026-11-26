"""Dimension/type parity against production residuals, including native IO."""
import ctypes as C
import importlib.util
import os
from pathlib import Path
import platform
import struct
import subprocess
import sys

import numpy as np
import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from hybrid_api import StaticCascadeQuery
spec = importlib.util.spec_from_file_location('dimension_reference', HERE/'test_static_cascade.py')
REF = importlib.util.module_from_spec(spec)
spec.loader.exec_module(REF)


def configuration(dim):
    padded = max(8, 1 << (dim-1).bit_length())
    quant = 4 if padded <= 128 else 2 if padded <= 256 else 1
    total = quant * min(padded, 512)
    return padded, min(256, total), total


@pytest.fixture(scope='module')
def dimension_libraries(tmp_path_factory):
    root = tmp_path_factory.mktemp('dimension-libraries')
    flags = ['-march=armv8.2-a+dotprod+fp16'] if platform.machine() == 'aarch64' else ['-march=x86-64']
    result = {}
    for total in (32, 64, 128, 256, 512):
        bits = min(256, total)
        path = root / f'cascade{bits}_{total}.so'
        subprocess.run(['cc', '-O2', *flags, f'-DRC_BITS={bits}', f'-DRC_TOTAL_BITS={total}',
            '-std=c11', '-fopenmp', '-shared', '-fPIC', str(HERE/'static_cascade.c'),
            str(HERE.parent/'page_graph/readonly_live.c'), '-o', str(path),
            '-lm', '-fopenmp', '-luring', '-lroaring', '-lxxhash', '-lpthread', '-lcurl'], check=True)
        result[total] = REF.bind(path)
    return result


def make_source(root, dim, lib, n=384):
    root.mkdir()
    index, residual, base = root/'index', root/'residual', root/'base.f16bin'
    index.mkdir(); residual.mkdir()
    padded, _, _ = configuration(dim)
    rng = np.random.default_rng(20261126+dim)
    vectors = rng.normal(size=(n, dim)).astype('f4')
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
    k, seed = 5, 52
    anchors = np.zeros((k, padded), 'f4')
    anchors[:, :dim] = rng.normal(size=(k, dim))
    anchors /= np.linalg.norm(anchors, axis=1, keepdims=True)
    base.write_bytes(struct.pack('<II', n, dim)+vectors.astype('<f2').tobytes())
    (index/'meta.txt').write_text(f'{k} {padded} 2 1 0.2 {n} {seed} {padded} {dim}\n')
    anchors.astype('<f4').tofile(index/'anchors.bin')
    np.ones(padded, '<f4').tofile(index/'scale.bin')
    offsets = [0]
    with (index/'blocks.bin').open('wb') as f:
        for cell in range(k):
            ids = [i for i in range(n) if cell < k-1 and cell in (i % (k-1), (i+1) % (k-1))]
            for i in ids:
                f.write(struct.pack('<I', i)+bytes(padded//8))
            offsets.append(offsets[-1]+len(ids)*(4+padded//8))
    np.asarray(offsets, '<u8').tofile(index/'offs.bin')
    handle = lib.anchor_index_open(os.fsencode(index), os.fsencode(base), 1)
    assert handle
    try:
        assert lib.anchor_index_build_residual(handle, os.fsencode(residual)) == 0
    finally:
        lib.anchor_index_close(handle)
    return index, residual, base, vectors, anchors


@pytest.mark.parametrize('dim', [1, 7, 8, 9, 16, 17, 32, 33, 64, 65, 128, 129, 256, 257, 384, 512, 513, 768, 1024])
def test_dimensions_match_original_residuals(dim, dimension_libraries, tmp_path):
    padded, bits, total = configuration(dim)
    lib = dimension_libraries[total]
    index, residual, base, vectors, anchors = make_source(tmp_path/'source', dim, lib)
    out = tmp_path/'cascade'; out.mkdir()
    assert lib.sc_build(*(os.fsencode(p) for p in (index, residual, base, out))) == 0
    header = struct.unpack('<12Q', (out/'meta.bin').read_bytes()[:96])
    assert header[3:5] == (dim, padded)
    assert (out/'meta.bin').stat().st_size == 96+5*(32+dim+4)+header[8]//4096*8+8
    assert header[1] == (bits if dim == 1024 else (2<<32)|(total<<16)|bits)
    reference = lib.sc_reference_open(*(os.fsencode(p) for p in (index, residual, base)))
    assert reference
    try:
        assert lib.sc_reference_prepare(reference, 5, 64) == 0
        with StaticCascadeQuery(lib._name, out, base, expected_text_generation=0,
                                expected_documents=len(vectors), probes=5, pool=2048, rerank=64) as query:
            assert query.dim == dim and query.vector_bytes == dim*2
            assert len(list(query.iter_assignments())) == len(vectors)*2
            for q in vectors[[0, 9, 83]]:
                expected = REF.query(lib, reference, q, 5, 0, reference=True)
                actual = query.search(q)
                assert expected[0] == 10
                # In 1d normalization creates only two values; all positive
                # neighbors tie exactly. Legacy residual_heap does not impose
                # the cascade's document-ID tie order on that shortlist.
                if dim != 1:
                    np.testing.assert_array_equal(actual[0], expected[1])
                else:
                    assert len(set(actual[0])) == 10
                np.testing.assert_array_equal(actual[1], expected[2])
                assert actual[2]['stage1_scored'] == expected[3].stage1_scored
                assert actual[2]['stage2_scored'] == len(vectors)*2
                packed = query.normalize_vector_f16(q)
                assert len(packed) == dim*2
                score = query.score_f16_batch(q, packed)[0]
                assert abs(float(score)-1) < 0.001
            child = query.fork()
            query.close()
            try:
                result = child.search(vectors[0])
                ref = REF.query(lib, reference, vectors[0], 5, 0, reference=True)
                if dim != 1:
                    np.testing.assert_array_equal(result[0], ref[1])
                np.testing.assert_array_equal(result[1], ref[2])
            finally:
                child.close()
    finally:
        lib.sc_reference_close(reference)


@pytest.mark.parametrize('dim', [1, 128, 768, 1024])
def test_empty_dimension_base_and_live_helpers(dim, dimension_libraries, tmp_path):
    _, _, total = configuration(dim)
    lib = dimension_libraries[total]
    index, residual, base, _, _ = make_source(tmp_path/'source', dim, lib, n=0)
    out = tmp_path/'cascade'; out.mkdir()
    assert lib.sc_build(*(os.fsencode(p) for p in (index,residual,base,out))) == 0
    with StaticCascadeQuery(lib._name,out,base,expected_text_generation=0,expected_documents=0) as query:
        q = np.ones(dim, 'f4')
        ids, _, stats = query.search(q)
        assert len(ids) == stats['stage1_reads'] == stats['rerank_reads'] == 0
        assert list(query.iter_assignments()) == []
        assert len(query.normalize_vector_f16(q)) == 2*dim
        assert query.probes == 5


@pytest.mark.parametrize('dim', [7, 128, 256, 768])
def test_native_width_filters_live_publication_and_reopen(dim, dimension_libraries, tmp_path):
    sys.path.insert(0, str(HERE.parents[1]/'scripts'))
    from fissiondb import TextIndex, LiveHybridIndex
    _, _, total = configuration(dim)
    lib = dimension_libraries[total]
    index, residual, base, _, _ = make_source(tmp_path/'source', dim, lib, n=0)
    out = tmp_path/'cascade'; out.mkdir()
    assert lib.sc_build(*(os.fsencode(p) for p in (index,residual,base,out))) == 0
    empty = tmp_path/'empty'; empty.write_bytes(b'')
    category, ordered = tmp_path/'category.col', tmp_path/'date.col'
    with StaticCascadeQuery(lib._name,out,base,expected_text_generation=0,expected_documents=0) as plain:
        assert plain.lib.sc_category_build(plain._handle,os.fsencode(empty),os.fsencode(category),2) == 0
        assert plain.lib.sc_range_build(plain._handle,os.fsencode(empty),None,os.fsencode(ordered),3) == 0
    q = np.arange(1, dim+1, dtype='f4')
    with TextIndex(tmp_path/'text.db',ordered_fields={'date':'timestamp'},readers=2) as text:
        with StaticCascadeQuery(lib._name,out,base,expected_text_generation=0,expected_documents=0,
            columns={'group':(category,'category'),'date':(ordered,'timestamp')},
            category_maps={'group':{}}) as query:
            with LiveHybridIndex(text,query,start_worker=False,query_sessions=2) as live:
                assert live.prepare_base()
                assert live.dimension == dim and live.vector_bytes == dim*2
                r = live.submit_upsert(17,'freshword',q,{'group':'b','date':1234},operation_id='add')
                assert not live.wait_visible(r.sequence,0)
                assert live.publish() == r.sequence
                result = live.search(q,'freshword',where={'group':'b','date':{'gte':1234}},backend='fts5')
                assert result[0] == [17] and result[2]['dense_ids'] == [17]
                assert live.search(q,'freshword',where={'group':{'exists':True}},backend='fts5')[0] == [17]
                assert result[2]['dense_scores'][0] > .999
                assert not live.search(q,'freshword',where={'date':{'lt':1234}},backend='fts5')[0]
                live.submit_upsert(17,'replacement',-q,{'group':'a','date':5678},operation_id='update')
                live.publish()
                changed = live.search(q,'replacement',where={'group':'a'},backend='fts5')
                assert changed[0] == [17] and changed[2]['dense_scores'][0] < -.999
                live.submit_delete(17,operation_id='pending-delete')
            with LiveHybridIndex(text,query,start_worker=False) as reopened:
                assert reopened.stats()['pending'] == 1
                reopened.publish()
                assert not reopened.search(q,'replacement',backend='fts5')[0]
