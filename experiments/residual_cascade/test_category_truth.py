"""Small independent oracles for benchmark metadata and filtered ground truth."""
import importlib.util
import json
from pathlib import Path
import struct

import numpy as np
import pytest


SPEC = importlib.util.spec_from_file_location('category_truth', Path(__file__).with_name('category_truth.py'))
GT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(GT)


@pytest.fixture
def fixture(tmp_path):
    rng = np.random.default_rng(90472)
    x = rng.normal(size=(317, 16)).astype('<f2')
    x[8] = x[7]  # An exact tie must be resolved by ID, across streamed blocks.
    q = np.concatenate((x[[7]].astype('f4'), rng.normal(size=(5, 16)).astype('f4')))
    base = tmp_path / 'base.f16bin'
    base.write_bytes(struct.pack('<II', *x.shape) + x.tobytes())
    workload = tmp_path / 'workload.npz'
    np.savez(workload, queries=q, ids=np.tile(np.arange(10, dtype=np.uint32), (len(q), 1)),
             partitions=np.array(['calibration'] * 2 + ['validation'] * 4))
    return tmp_path, base, workload, x, q


def test_metadata_is_stream_size_independent_and_missing(fixture):
    root, base, _, _, _ = fixture
    a = GT.generate_values(base, root / 'a', (2, 100, 10000), block_rows=17,
                           missing_per_million=110000)
    b = GT.generate_values(base, root / 'b', (2, 100, 10000), block_rows=128,
                           missing_per_million=110000)
    assert a['fields'] == b['fields']
    for field in a['fields']:
        assert (root / 'a' / field['path']).read_bytes() == (root / 'b' / field['path']).read_bytes()
        assert 0 < field['missing_count'] < len(fixture[3])
    with pytest.raises(FileExistsError):
        GT.generate_values(base, root / 'a', (2, 100, 10000))


def test_streamed_truth_matches_independent_dense_filter(fixture):
    root, base, workload, vectors, queries = fixture
    output = root / 'study'
    manifest = GT.generate_values(base, output, (2, 100, 10000), block_rows=71,
                                  missing_per_million=100000)
    report = GT.generate_truth(base, workload, output, calibration=2, validation=4,
                               combinations=True, block_rows=13, backend='cpu')
    assert report['source_unchanged']
    assert report['math'] == 'CPU float64 cosine'
    assert report['max_cosine_error_vs_float64'] < 1e-14
    cases = json.loads((output / 'cases.json').read_text())['cases']
    assert [c['name'] for c in cases] == ['eq-2', 'eq-100', 'eq-10000', 'in-100-2', 'and-2-100']
    columns = {f['cardinality']: np.fromfile(output / f['path'], '<u4') for f in manifest['fields']}
    x = vectors.astype('f8'); x /= np.linalg.norm(x, axis=1, keepdims=True)
    q = queries.astype('f8'); q /= np.linalg.norm(q, axis=1, keepdims=True)
    with np.load(output / 'truth.npz', allow_pickle=False) as truth:
        assert truth['query_ids'].tolist() == list(range(6))
        assert truth['partitions'].tolist() == ['calibration'] * 2 + ['validation'] * 4
        assert truth['predicate_values'].shape == (5, 6, 4)
        assert truth['predicate_lengths'].shape == (5, 6, 2)
        for ci, case in enumerate(cases):
            for qi in range(len(q)):
                # Independent list predicate; do not reuse predicate_mask.
                allowed = np.ones(len(x), dtype=bool)
                at = 0
                for fi, cardinality in enumerate(case['fields']):
                    length = int(truth['predicate_lengths'][ci, qi, fi])
                    wanted = truth['predicate_values'][ci, qi, at:at + length]
                    allowed &= np.isin(columns[cardinality], wanted)
                    at += length
                ids = np.flatnonzero(allowed)
                scores = x[ids] @ q[qi]
                order = np.lexsort((ids, -scores))[:10]
                result_ids, result_scores = truth['ids'][ci, qi], truth['scores'][ci, qi]
                assert int(truth['match_counts'][ci, qi]) == len(ids)
                np.testing.assert_array_equal(result_ids[:len(order)], ids[order])
                np.testing.assert_allclose(result_scores[:len(order)], scores[order], atol=1e-14)
                assert np.all(result_ids[len(order):] == GT.MISSING)
                assert np.all(np.isneginf(result_scores[len(order):]))
    with pytest.raises(FileExistsError):
        GT.generate_truth(base, workload, output, calibration=2, validation=4, backend='cpu')


def test_topk_boundary_ties_choose_lowest_ids():
    ids, scores = GT.merge_topk(np.array([100, 101], 'u4'), np.array([0.5, 0.5]),
                                np.array([9, 3, 1, 12], 'u4'), np.array([0.5] * 4), 2)
    assert ids.tolist() == [1, 3]
    assert scores.tolist() == [0.5, 0.5]


def test_corrupt_values_and_bad_inputs_rejected(fixture):
    root, base, _, _, queries = fixture
    output = root / 'study'
    manifest = GT.generate_values(base, output, (2,), block_rows=11)
    cases, values, lengths = GT.make_predicates(manifest['fields'], np.arange(len(queries)))
    path = output / manifest['fields'][0]['path']
    before = path.read_bytes()
    path.write_bytes(before[:-4])
    with pytest.raises(ValueError, match='length'):
        GT.exhaustive_filtered(base, queries, output, manifest['fields'], cases, values, lengths, backend='cpu')
    path.write_bytes(struct.pack('<I', 3) + before[4:])
    with pytest.raises(ValueError, match='Out-of-range'):
        GT.exhaustive_filtered(base, queries, output, manifest['fields'], cases, values, lengths, backend='cpu')
    path.write_bytes(struct.pack('<I', 1 - struct.unpack('<I', before[:4])[0]) + before[4:])
    with pytest.raises(RuntimeError, match='SHA256'):
        GT.exhaustive_filtered(base, queries, output, manifest['fields'], cases, values, lengths, backend='cpu')
    with pytest.raises(ValueError):
        GT.exhaustive_filtered(base, np.zeros_like(queries), output, manifest['fields'], cases, values, lengths, backend='cpu')
    with pytest.raises(ValueError):
        GT.generate_values(base, root / 'invalid', (2, 2))


def test_readonly_source_and_query_partition_selection(fixture):
    root, base, workload, _, _ = fixture
    before_base, before_workload = GT.sha256(base), GT.sha256(workload)
    output = root / 'study'
    GT.generate_values(base, output, (2,))
    GT.generate_truth(base, workload, output, calibration=1, validation=2, backend='cpu', block_rows=32)
    with np.load(output / 'truth.npz') as z:
        assert z['query_ids'].tolist() == [0, 2, 3]
        assert z['partitions'].tolist() == ['calibration', 'validation', 'validation']
    assert GT.sha256(base) == before_base
    assert GT.sha256(workload) == before_workload
