"""Atomic live publication against real cascade, range filters and native BMW."""
import importlib.util
import os
from pathlib import Path
import sqlite3
import sys
import threading

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
spec = importlib.util.spec_from_file_location(
    'live_real_fixture', ROOT / 'experiments/residual_cascade/test_hybrid_api.py')
H = importlib.util.module_from_spec(spec)
spec.loader.exec_module(H)
libraries, source, built = H.libraries, H.source, H.built
range_columns, text_corpus = H.range_columns, H.text_corpus
from fissiondb import TextIndex, LiveHybridIndex


@pytest.fixture
def real(tmp_path, text_corpus, built, source, range_columns):
    library = os.environ.get('FISSIONDB_TEXT_NATIVE_LIBRARY')
    if not library:
        pytest.skip('Set FISSIONDB_TEXT_NATIVE_LIBRARY for the real hybrid path')
    path = tmp_path / 'live.db'
    with sqlite3.connect(text_corpus) as src, sqlite3.connect(path) as dst:
        src.backup(dst)
    text = TextIndex(path, cache_bytes=4*1024**2, readers=3, native_library=library)
    text.rebuild_block_max(block_size=32)
    text.build_ordered_index()
    vector = H.cascade(built, source, range_columns, text)
    live = LiveHybridIndex(text, vector, start_worker=False)
    assert live.prepare_base()
    try:
        yield live, text, vector, source[4][3]
    finally:
        live.close()
        vector.close()
        text.close()


def query(live, q, word='keyword', where=None):
    return live.search(q, word, rank_window=100, lexical_window=100,
                       where=where, backend='block-max-wand-native')


def test_real_empty_overlay_has_identical_hybrid_results(real):
    live, text, vector, q = real
    for where in (None, {'group': 'group1'}, {'integer': {'gte': 100, 'lt': 500}}):
        old = text.hybrid_search(vector, q, 'keyword', rank_window=100,
                                where=where)
        current = query(live, q, where=where)
        assert current[:2] == old[:2]
        assert current[2]['delta_scored'] == 0
        assert current[2]['shadow_assignments'] == 0


def test_real_insert_replace_delete_resurrect_and_filter_boundaries(real):
    live, text, vector, q = real
    old = query(live, q)
    victim = old[2]['dense_ids'][0]
    newmeta = {'group': 'group1', 'date': 1000, 'integer': 9999, 'float': 3.5}
    r1 = live.submit_upsert(5000, 'uniquelivetoken', q, newmeta, operation_id='add')
    r2 = live.submit_upsert(victim, 'uniquelivetoken', -q, newmeta, operation_id='replace')
    assert not r1.visible and not r2.visible
    assert query(live, q)[:2] == old[:2]
    assert live.publish() == r2.sequence
    where = {'date': {'gte': 1000, 'lt': 1001}, 'group': 'group1'}
    visible = query(live, q, 'uniquelivetoken', where)
    assert set(visible[0]) == {5000, victim}
    assert visible[2]['dense_ids'] == [5000, victim]
    assert visible[2]['dense_scores'][0] > .999
    assert visible[2]['dense_scores'][1] < -.999
    unfiltered = query(live, q, 'uniquelivetoken')
    assert victim not in unfiltered[2]['dense_ids']  # stale positive vector cannot leak
    for where in ({'group': 'group0'}, {'date': {'gt': 1000}}, {'integer': {'lt': 9999}}):
        out = query(live, q, 'uniquelivetoken', where)
        assert 5000 not in out[2]['dense_ids'] and victim not in out[2]['dense_ids']
        assert not out[2]['lexical_ids']
    lexical = text.search('uniquelivetoken', top_k=100, backend='fts5')
    assert unfiltered[2]['lexical_ids'] == lexical[0]
    np.testing.assert_array_equal(unfiltered[2]['lexical_scores'], lexical[1])
    d1 = live.submit_delete(victim, operation_id='delete-base', expected_revision=1)
    d2 = live.submit_delete(5000, operation_id='delete-new', expected_revision=1)
    live.publish()
    gone = query(live, q, 'uniquelivetoken')
    assert not gone[2]['lexical_ids']
    assert victim not in gone[2]['dense_ids'] and 5000 not in gone[2]['dense_ids']
    assert live.wait_visible(d2.sequence, 0)
    restored = live.submit_upsert(victim, 'resurrectedtoken', q, newmeta,
                                 operation_id='resurrect', expected_revision=2)
    live.publish()
    out = query(live, q, 'resurrectedtoken', {'date': {'gte': 1000, 'lte': 1000}})
    assert out[0] == [victim] and out[2]['dense_ids'] == [victim]
    assert live.submit_delete(victim, operation_id='delete-base', expected_revision=1) == type(d1)(
        d1.sequence, d1.doc_id, d1.revision, d1.operation_id, d1.accepted_at, True)
    assert live.stats()['visible_seq'] == restored.sequence


def test_real_reader_keeps_one_snapshot_while_publication_commits(real, monkeypatch):
    live, text, vector, q = real
    baseline = query(live, q)
    entered, release = threading.Event(), threading.Event()
    original = vector.search
    results, errors = [], []
    def blocking(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return original(*args, **kwargs)
    monkeypatch.setattr(vector, 'search', blocking)
    def reader():
        try:
            results.append(query(live, q))
        except BaseException as exc:
            errors.append(exc)
    thread = threading.Thread(target=reader)
    thread.start()
    try:
        assert entered.wait(10)
        victim = baseline[2]['dense_ids'][0]
        receipt = live.submit_delete(victim, operation_id='during-read')
        assert live.publish() == receipt.sequence
    finally:
        release.set()
        thread.join(10)
    assert not thread.is_alive() and not errors
    assert results[0][:2] == baseline[:2]
    assert results[0][2]['visible_seq'] == 0
    monkeypatch.setattr(vector, 'search', original)
    following = query(live, q)
    assert following[2]['visible_seq'] == receipt.sequence
    assert victim not in following[2]['dense_ids'] and victim not in following[2]['lexical_ids']


def test_real_coordinator_reopens_with_published_and_pending_writes(real):
    live, text, vector, q = real
    generation = vector.expected_text_generation
    live.submit_upsert(5000, 'publishedtoken', q, {'group': 'group2'}, operation_id='published')
    live.publish()
    before = query(live, q, 'publishedtoken')
    pending = live.submit_delete(5000, operation_id='pending-delete')
    path, library = text.path, text.native_library
    live.close()
    text.close()
    with TextIndex(path, cache_bytes=4*1024**2, readers=3, native_library=library) as reopened_text:
        with LiveHybridIndex(reopened_text, vector, start_worker=False) as reopened:
            assert not reopened.prepare_base()
            assert vector.expected_text_generation == generation
            assert query(reopened, q, 'publishedtoken')[:2] == before[:2]
            assert reopened.stats()['pending'] == 1
            assert reopened.publish() == pending.sequence
            after = query(reopened, q, 'publishedtoken')
            assert not after[2]['lexical_ids'] and 5000 not in after[2]['dense_ids']


def test_real_pooled_queries_share_base_and_pin_independent_snapshots(real, monkeypatch):
    previous, text, vector, q = real
    previous.submit_upsert(5000, 'keyword pooledtoken', q,
        {'group': 'group1', 'date': 1000, 'integer': 9999, 'float': 3.5},
        operation_id='pool-insert')
    previous.publish()
    previous.close()
    predicates = [None, {'group': 'group1'}, {'group': 'group1', 'date': {'gte': 1000, 'lt': 1001}}]
    with LiveHybridIndex(text, vector, start_worker=False, query_sessions=text.readers) as live:
        assert not live.prepare_base()
        baselines = [query(live, q, 'pooledtoken', where) for where in predicates]
        memory = [session.session_memory() for session in [vector, *live._owned_queries]]
        assert all(item['shared_bytes'] == memory[0]['shared_bytes'] for item in memory)
        assert all(item['sessions'] == text.readers for item in memory)
        barrier = threading.Barrier(text.readers+1)
        release = threading.Event()
        outputs, errors = {}, []
        with monkeypatch.context() as patch:
            for session in [vector, *live._owned_queries]:
                original = session.search
                def blocking(*args, original=original, **kwargs):
                    barrier.wait(timeout=10)
                    assert release.wait(10)
                    return original(*args, **kwargs)
                patch.setattr(session, 'search', blocking)
            def reader(ordinal):
                try:
                    outputs[ordinal] = query(live, q, 'pooledtoken', predicates[ordinal])
                except BaseException as exc:
                    errors.append(exc)
            threads = [threading.Thread(target=reader, args=(i,)) for i in range(text.readers)]
            for thread in threads:
                thread.start()
            try:
                barrier.wait(timeout=10)
                assert text._pool.empty()
                receipt = live.submit_delete(5000, operation_id='pool-delete')
                assert live.publish() == receipt.sequence
            finally:
                release.set()
                for thread in threads:
                    thread.join(10)
            assert not errors and len(outputs) == text.readers
            assert all(not thread.is_alive() for thread in threads)
        for i, before in enumerate(baselines):
            during = outputs[i]
            assert during[:2] == before[:2]
            for key in ('lexical_ids', 'lexical_scores', 'dense_ids', 'dense_scores', 'visible_seq', 'generation'):
                assert during[2][key] == before[2][key]
            after = query(live, q, 'pooledtoken', predicates[i])
            assert after[2]['visible_seq'] == receipt.sequence
            assert 5000 not in after[2]['lexical_ids'] and 5000 not in after[2]['dense_ids']
            assert after[2]['query_sessions'] == text.readers
        owned = list(live._owned_queries)
    assert vector._handle and all(not session._handle for session in owned)
    assert vector.session_memory()['sessions'] == 1
    assert len(vector.search(q, top_k=10)[0]) > 0
