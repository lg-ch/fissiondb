"""Small real-index checks for exact live-overlay masking and rerank kernels."""
import ctypes as C
import importlib.util
from pathlib import Path
import shutil
import sys

import numpy as np
import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from hybrid_api import StaticCascadeQuery
from range_api import search_where

spec = importlib.util.spec_from_file_location('live_mask_ranges_fixture', HERE / 'test_static_ranges.py')
RANGE = importlib.util.module_from_spec(spec)
spec.loader.exec_module(RANGE)
BASE = RANGE.BASE
libraries, source, built = BASE.libraries, BASE.source, BASE.built
range_columns = RANGE.range_columns


def opened(built, source, range_columns=None, paged=False, **budgets):
    columns = None
    if range_columns:
        columns = {'integer': (range_columns[0]['integer']['path'], 'int64'),
                   'group': (range_columns[1], 'category')}
    return StaticCascadeQuery(built[1]._name, built[0], source[3],
        expected_documents=1536, expected_text_generation=0, columns=columns,
        pages=range_columns[3] if paged else None,
        probes=9, pool=budgets.get('pool', 8192), rerank=budgets.get('rerank', 1536))


def assignments(vector, selected):
    return np.asarray([(cell << 32) | position for doc, cell, position
                       in vector.iter_assignments() if selected(doc)], dtype=np.uint64)


def test_assignment_enumeration_and_kernel_scores_match_base(built, source):
    with opened(built, source) as vector:
        mapping = list(vector.iter_assignments())
        assert len(mapping) == 3072 and vector.cells == 9
        for cell in range(8):
            rows = [(doc, pos) for doc, c, pos in mapping if c == cell]
            expected = [i for i in range(1536) if cell in (i % 8, (i+1) % 8)]
            assert rows == list(zip(expected, range(len(expected))))
        raw = np.fromfile(source[3], dtype='<u2', offset=8).reshape(1536, 1024)
        for q in source[4][:3]:
            ids, scores, _ = vector.search(q, top_k=100)
            exact = vector.score_f16_batch(q, raw[ids].tobytes())
            np.testing.assert_array_equal(scores, exact)
        assert vector.score_f16_batch(source[4][0], b'').size == 0


@pytest.mark.parametrize('paged', [False, True])
@pytest.mark.parametrize('where', [None, {'group': {'in': [1, 3]}}, {'integer': {'gte': -300, 'lte': 300}}])
def test_mask_matches_full_valid_result_list_before_top_k(built, source, range_columns, paged, where):
    with opened(built, source, range_columns, paged) as vector:
        q = source[4][3]
        baseline, base_scores, _ = vector.search(q, top_k=1536, where=where)
        # Remove almost all high ranks, exposing late valid neighbors.
        removed = set(map(int, baseline[:min(500, len(baseline)//2)]))
        mask = assignments(vector, removed.__contains__)
        ids, scores, stats = vector.search(q, top_k=100, where=where, excl_assignments=mask)
        keep = [i for i, doc in enumerate(baseline) if int(doc) not in removed][:100]
        np.testing.assert_array_equal(ids, baseline[keep])
        np.testing.assert_array_equal(scores, base_scores[keep])
        empty_ids, empty_scores, empty_stats = vector.search(q, top_k=100, where=where, excl_assignments=[])
        original_ids, original_scores, original_stats = vector.search(q, top_k=100, where=where)
        np.testing.assert_array_equal(empty_ids, original_ids)
        np.testing.assert_array_equal(empty_scores, original_scores)
        for key in ('stage1_scored', 'stage1_reads', 'stage1_bytes', 'stage2_scored', 'rerank_reads'):
            assert empty_stats[key] == original_stats[key]
        assert not set(map(int, ids)) & removed


@pytest.mark.parametrize('paged', [False, True])
def test_sparse_survivors_do_not_lose_pool_slots(built, source, range_columns, paged, tmp_path):
    # An independent category encodes the same eligible documents; both paths
    # must see exactly the same input to their very small prefix/rerank heaps.
    with opened(built, source, range_columns, paged, pool=64, rerank=32) as vector:
        q = source[4][3]
        survivors = set(range(1500, 1536))
        mask = assignments(vector, lambda doc: doc not in survivors)
        raw = np.asarray([int(doc in survivors) for doc in range(1536)], dtype='<u4')
        raw_path, column_path = tmp_path/'eligible.raw', tmp_path/'eligible.category'
        raw.tofile(raw_path)
        assert vector.lib.sc_category_build(vector._handle, bytes(raw_path), bytes(column_path), 2) == 0
        column = vector.lib.sc_category_open(vector._handle, bytes(column_path))
        assert column
        try:
            expected = search_where(vector.lib, vector._handle, q, {'eligible': (column, 'category')},
                {'eligible': 1}, pages=vector._pages, probes=9, pool=64, rerank=32)
            actual = vector.search(q, excl_assignments=mask)
            np.testing.assert_array_equal(actual[0], expected[0])
            np.testing.assert_array_equal(actual[1], expected[1])
            for key in ('stage1_scored', 'stage2_scored', 'stage2_bytes', 'rerank_reads'):
                assert actual[2][key] == getattr(expected[2], key)
            assert actual[2]['stage1_scored'] == 72
            assert set(map(int, actual[0])) <= survivors
        finally:
            vector.lib.sc_category_close(column)


@pytest.mark.parametrize('paged', [False, True])
def test_all_masked_and_partial_assignment(built, source, range_columns, paged):
    with opened(built, source, range_columns, paged) as vector:
        mask = assignments(vector, lambda doc: True)
        ids, _, stats = vector.search(source[4][3], excl_assignments=mask)
        assert len(ids) == 0 and stats['stage1_scored'] == stats['rerank_reads'] == 0
        if paged:
            assert stats['stage1_reads'] == stats['stage1_bytes'] == 0
        # A document has two assignments: removing just one is not a document deletion.
        slots = assignments(vector, lambda doc: doc == 0)
        assert len(slots) == 2
        ids, _, _ = vector.search(source[4][1], excl_assignments=slots[:1])
        assert 0 in ids


@pytest.mark.parametrize('paged', [False, True])
def test_fully_shadowed_cells_do_not_consume_probe_budget(built, source, range_columns, paged):
    with opened(built, source, range_columns, paged) as vector:
        # Leave cell7 and the originally empty cell8 eligible. The query is
        # opposite cell7, so without routing exclusion top2 are shadowed cells.
        anchors = np.fromfile(source[1]/'anchors.bin', '<f4').reshape(9, 1024)
        q = np.ascontiguousarray(-anchors[7])
        mask = np.asarray([(cell << 32) | pos for doc, cell, pos in vector.iter_assignments()
                           if cell != 7], dtype=np.uint64)
        expected = vector.search(q, excl_assignments=mask)
        vector.probes = 2
        actual = vector.search(q, excl_assignments=mask)
        np.testing.assert_array_equal(actual[0], expected[0])
        np.testing.assert_array_equal(actual[1], expected[1])
        assert len(actual[0]) == 10 and actual[2]['stage1_scored'] == 384
        assert actual[2]['metadata']['eligible_cells'] == 2


@pytest.mark.parametrize('values', [[0, 0], [1, 0], [9 << 32], [384], [0xffffffff]])
def test_native_rejects_invalid_positions_or_sort_order(built, source, values):
    with opened(built, source) as vector:
        with pytest.raises(OSError):
            vector.search(source[4][0], excl_assignments=np.array(values, dtype=np.uint64))


@pytest.mark.parametrize('values', [[-1], [1.5], [True], [[0]], iter([0])])
def test_python_rejects_invalid_exclusion_types(built, source, values):
    with opened(built, source) as vector:
        with pytest.raises(ValueError):
            vector.search(source[4][0], excl_assignments=values)


def test_normalization_half_rounding_and_invalid_batches(built, source):
    with opened(built, source) as vector:
        q = np.ones(1024, dtype='f4')
        q[1:20] = np.ldexp(np.arange(1, 20, dtype='f4'), -20)
        norm = np.float32(0)
        for value in q:
            norm = np.float32(norm + value * value)
        expected = (q / np.sqrt(norm)).astype('<f2').tobytes()
        assert vector.normalize_vector_f16(q) == expected
        for invalid in (np.zeros(1024, 'f4'), np.full(1024, np.inf, 'f4'), np.ones(1023, 'f4')):
            with pytest.raises(ValueError):
                vector.normalize_vector_f16(invalid)
        for invalid in (b'x', bytes(1025*2048), np.full(1024, np.nan, '<f2').tobytes()):
            with pytest.raises(ValueError):
                vector.score_f16_batch(q, invalid)


def test_native_cap_is_checked_before_dereferencing_array(built, source):
    from category_run import CategoryStats
    from run import Stats
    with opened(built, source) as vector:
        q = source[4][0]
        ids, scores = np.empty(10, 'u4'), np.empty(10, 'f4')
        stats, metadata = Stats(), CategoryStats()
        one = (C.c_uint64 * 1)(0)
        args = (vector._handle, q.ctypes.data, 9, 8192, 1536, 10,
                None, None, None, 0, None, 0, ids.ctypes.data, scores.ctypes.data,
                C.byref(stats), C.byref(metadata), None)
        assert vector.lib.sc_query_where_masked_k(*args, one, 4_194_305) == -1
        assert vector.lib.sc_query_where_masked_k(*args, None, 1) == -1
        assert vector.lib.sc_score_f16_batch(q.ctypes.data, None, 1025, None) == -1


def test_fingerprint_is_stable_and_initial_generation_is_immutable(built, source, range_columns):
    import json
    with opened(built, source, range_columns, True) as vector:
        before = vector.binding_fingerprint()
        assert json.loads(json.dumps(before)) == before
        vector.search(source[4][0])
        vector.expected_text_generation = 100
        assert vector.binding_fingerprint() == before
        assert set(before['files']) == {'base', 'meta.bin', 'prefix.bin', 'suffix.bin',
                                       'column:group', 'column:integer', 'prefix_pages'}
        assert before['initial_text_generation'] == 0


def test_iterator_authenticates_suffix_without_touching_source(built, source, tmp_path):
    root = tmp_path/'damaged'
    shutil.copytree(built[0], root)
    suffix = root/'suffix.bin'
    with suffix.open('r+b') as f:
        byte = f.read(1)
        f.seek(0); f.write(bytes([byte[0] ^ 1]))
    with StaticCascadeQuery(built[1]._name, root, source[3],
            expected_documents=1536, expected_text_generation=0) as vector:
        with pytest.raises(OSError, match='checksum'):
            next(vector.iter_assignments())
