"""Cheap correctness guards for benchmark selection and reference provenance."""
import importlib.util
import json
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location('hybrid_benchmark_test', Path(__file__).with_name('bench_hybrid.py'))
BENCH = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BENCH)
from fissiondb.text import reciprocal_rank_fusion


def attempt(window, probes, quality, milliseconds):
    return dict(lexical_window=window, probes=probes,
                rrf_recall_at_10=dict(mean=quality), latency_ms=dict(p50=milliseconds))


def test_reference_matches_public_rrf_ties_and_asymmetric_lists():
    lexical = list(range(100))
    dense = list(range(90, -1, -1))+list(range(100, 109))
    for window in (20, 50, 100):
        assert BENCH.rrf_reference(lexical[:window], dense) == reciprocal_rank_fusion(
            (lexical[:window], dense), top_k=10, rank_constant=60)
    ids, scores = BENCH.rrf_reference([11], [3])
    assert ids == [3, 11] and scores[0] == scores[1]
    with pytest.raises(ValueError, match='Duplicate'):
        BENCH.rrf_reference([1, 1], [2])


def test_selection_keeps_required_baseline_and_rejects_fast_low_recall():
    selected = BENCH.choose_calibration([
        attempt(100, 768, .96, 200), attempt(100, 1536, .99, 230),
        attempt(50, 768, .90, 80), attempt(50, 1536, .98, 120),
        attempt(20, 768, .80, 30), attempt(20, 12288, .97, 60)])
    assert selected['baseline']['probes'] == 1536
    assert selected['alternative']['lexical_window'] == 50
    assert selected['alternative']['probes'] == 1536
    assert selected['alternative']['calibration_target_met']
    large = attempt(100, 6144, .99, 100) | dict(pool=8000, rerank=1000)
    selection = BENCH.choose_calibration([large])['baseline']
    assert selection['pool'] == 8000 and selection['rerank'] == 1000


def test_unmet_target_stays_explicit_and_has_no_alternative():
    selected = BENCH.choose_calibration([
        attempt(100, 768, .9, 80), attempt(100, 12288, .97, 150),
        attempt(50, 12288, .95, 100), attempt(20, 12288, .92, 50)])
    assert selected['baseline']['probes'] == 12288
    assert not selected['baseline']['calibration_target_met']
    assert selected['alternative'] is None
    with pytest.raises(ValueError, match='obligatory'):
        BENCH.choose_calibration([attempt(20, 768, 1, 10)])


@pytest.mark.parametrize('ids,scores', [([0, 0], [1, .5]), ([3], [1]),
                                      ([-1], [1]), ([0], [float('nan')]), ([0], [])])
def test_invalid_results_never_count_as_verified(ids, scores):
    with pytest.raises(RuntimeError, match='Malformed'):
        BENCH.checked_ranking(ids, scores, 3, 100)


def test_imported_oracle_binds_text_ids_and_snapshot_and_allows_short_exact_list(tmp_path):
    database = tmp_path/'text.db'
    database.write_bytes(b'private-snapshot-placeholder')
    path = tmp_path/'lexical.json'
    panel = [dict(id='q', text='rareword')]
    raw = dict(kind='Exact FTS5 BM25 top100 on fixed text snapshot',
               database=BENCH.identity(database), queries=[dict(query=panel[0], ids=[7], scores=[2.0])])
    path.write_text(json.dumps(raw))
    assert BENCH.imported_lexical(path, database, panel) == {'q': dict(ids=[7], scores=[2.0])}
    raw['queries'][0]['query'] = dict(id='q', text='different')
    path.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match='another query'):
        BENCH.imported_lexical(path, database, panel)
    raw['queries'][0]['query'] = panel[0]
    raw['database']['inode'] += 1
    path.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match='another database'):
        BENCH.imported_lexical(path, database, panel)
    raw['database'] = BENCH.identity(database)
    raw['kind'] = 'top10'
    path.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match='top100'):
        BENCH.imported_lexical(path, database, panel)


def test_asymmetric_recall_is_against_full_reference_not_shortened_oracle():
    dense = list(range(100, 200))
    lexical = list(range(100))
    full_ids, _ = BENCH.rrf_reference(lexical, dense)
    altered_ids, _ = BENCH.rrf_reference(lexical[:2], dense)
    assert BENCH.recall(altered_ids, full_ids) < 1
    assert BENCH.recall(altered_ids, altered_ids) == 1
