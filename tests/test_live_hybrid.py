"""Atomic publication, durable acceptance and bounded live overlay contracts."""
from dataclasses import asdict
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from fissiondb import TextIndex, LiveHybridIndex, LiveBackpressure, LiveConflict
from fissiondb import _text_bmw


def vector(x=1, y=0):
    result = np.zeros(1024, dtype=np.float32)
    result[0], result[1] = x, y
    return result


class FakeVectors:
    """Exact tiny base implementing the native adapter's public protocol."""
    def __init__(self, docs, generation, metadata=None, ordered_fields=None):
        self.docs = dict(docs)
        self.metadata = metadata or {i: {} for i in docs}
        self.documents = len(docs)
        self.cells = 2
        self.rerank = 100
        self.expected_text_generation = generation
        self.index = self
        self.float_specs = {}
        self.ordered_fields = dict(ordered_fields or {})
        self.before_search = None
        self.binding = 'same-immutable-files'
        self.last_exclusions = None
        self.closed = False
        self.forks = []

    def fork(self):
        session = FakeVectors(self.docs, self.expected_text_generation, self.metadata,
                              self.ordered_fields)
        session.docs = self.docs
        session.binding = self.binding
        session.rerank = self.rerank
        session.before_search = self.before_search
        self.forks.append(session)
        return session

    def close(self):
        self.closed = True

    def binding_fingerprint(self):
        return dict(binding=self.binding, generation=self.expected_text_generation,
                    documents=self.documents, ordered=self.ordered_fields)

    def iter_assignments(self):
        # Replicate each document twice, exercising removal of all occurrences.
        for cell in range(2):
            for pos, doc in enumerate(sorted(self.docs)):
                yield doc, cell, pos

    def normalize_vector_f16(self, v):
        v = np.asarray(v, dtype=np.float32)
        if v.shape != (1024,) or not np.isfinite(v).all() or not np.linalg.norm(v):
            raise ValueError('Invalid vector')
        return (v/np.linalg.norm(v)).astype('<f2').tobytes()

    def score_f16_batch(self, query, packed):
        query = np.asarray(query, np.float32)
        query = query/np.linalg.norm(query)
        return np.frombuffer(packed, '<f2').reshape(-1, 1024).astype(np.float32) @ query

    @staticmethod
    def matches(meta, where):
        for field, condition in (where or {}).items():
            value = meta.get(field)
            if isinstance(condition, dict):
                for op, bound in condition.items():
                    if op == 'exists' and (value is not None) != bound:
                        return False
                    if value is None:
                        return False
                    if op == 'eq' and value != bound:
                        return False
                    if op == 'in' and value not in bound:
                        return False
                    if op == 'gte' and value < bound:
                        return False
                    if op == 'gt' and value <= bound:
                        return False
                    if op == 'lte' and value > bound:
                        return False
                    if op == 'lt' and value >= bound:
                        return False
            elif value != condition:
                return False
        return True

    def search(self, query, *, top_k, where, excl_assignments):
        if self.closed:
            raise RuntimeError('Fake vector session is closed')
        if self.before_search:
            self.before_search()
        self.last_exclusions = list(excl_assignments)
        excluded = set(excl_assignments)
        candidates = []
        for pos, doc in enumerate(sorted(self.docs)):
            if all(((cell << 32) | pos) in excluded for cell in range(2)):
                continue
            if self.matches(self.metadata[doc], where):
                score = float(self.score_f16_batch(query, self.normalize_vector_f16(self.docs[doc]))[0])
                candidates.append((doc, score))
        candidates.sort(key=lambda row: (-row[1], row[0]))
        return [i for i, _ in candidates[:top_k]], [s for _, s in candidates[:top_k]], {}


@pytest.fixture
def corpus(tmp_path):
    t = TextIndex(tmp_path/'text.db', cache_bytes=2*1024**2, readers=3,
                  ordered_fields={'date': 'int64'})
    docs = {0: vector(1, 0), 1: vector(.9, .1), 2: vector(0, 1), 3: vector(-1, 0)}
    metadata = {i: {'group': 'old', 'date': i} for i in docs}
    t.upsert_batch((i, 'old common ' + ('word '*i), metadata[i]) for i in docs)
    t.rebuild_block_max()
    t.build_ordered_index()
    q = FakeVectors(docs, t.stats()['generation'], metadata, t.ordered_fields)
    yield t, q
    t.close()


def opened(corpus, **kwargs):
    t, q = corpus
    live = LiveHybridIndex(t, q, start_worker=False, **kwargs)
    assert live.prepare_base() is True
    return live


def search(live, **kwargs):
    return live.search(vector(), 'old fresh common', top_k=4, rank_window=10,
                       lexical_window=10, **kwargs)


def test_acceptance_publication_replay_reopen_and_bmw(corpus):
    t, q = corpus
    with opened(corpus) as live:
        before = search(live)
        assert before[2]['visible_seq'] == 0
        r = live.submit_upsert(0, 'fresh common', vector(0, 1),
                              {'group': 'new', 'date': 20}, operation_id='replace', expected_revision=0)
        assert asdict(r)['sequence'] == 1 and not r.visible
        assert live.stats()['pending'] == 1
        assert not live.wait_visible(1, timeout=0)
        assert search(live)[:2] == before[:2]
        assert live.publish() == 1
        assert live.wait_visible(1, timeout=0)
        result = search(live)
        assert result[2]['visible_seq'] == 1
        assert q.last_exclusions == [0, 1 << 32]
        assert result[2]['dense_ids'][0] == 1
        assert result[2]['delta_scored'] == 1
        assert result[2]['shadow_buffer_bytes'] == 16
        retry = live.submit_upsert(0, 'fresh common', vector(0, 1),
                {'date': 20, 'group': 'new'}, operation_id='replace', expected_revision=0)
        assert retry.sequence == 1 and retry.visible
        assert live.stats()['accepted_seq'] == 1
        with pytest.raises(LiveConflict):
            live.submit_delete(0, operation_id='replace')
        with pytest.raises(LiveConflict):
            live.submit_delete(0, operation_id='stale', expected_revision=0)
        assert search(live, where={'group': 'new', 'date': {'gte': 20}})[2]['dense_ids'] == [0]
        with t._lease() as c:
            assert t._search(c, 'fresh old', 10, None, 'any', 'fts5')[:2] == t._search(
                c, 'fresh old', 10, None, 'any', 'block-max-wand')[:2]
            assert c.execute('SELECT vector FROM live_operations WHERE seq=1').fetchone() == (None,)
    with LiveHybridIndex(t, q, start_worker=False) as live:
        assert live.prepare_base() is False
        assert live.stats()['visible_seq'] == 1
        assert search(live)[2]['dense_ids'][0] == 1


def test_deletion_suppression_resurrection_and_global_bm25(corpus):
    t, q = corpus
    with opened(corpus) as live:
        for i in range(3):
            live.submit_delete(i, operation_id=f'delete-{i}')
        live.submit_delete(400, operation_id='unknown-delete')
        live.publish()
        assert search(live)[2]['dense_ids'] == [3]
        assert search(live)[2]['lexical_ids'] == [3]
        assert live.stats()['shadow_assignments'] == 6
        receipt = live.submit_upsert(0, 'fresh '*30, vector(), {'group': 'new'},
                                     operation_id='resurrect', expected_revision=1)
        assert receipt.revision == 2
        live.publish()
        assert search(live)[2]['dense_ids'] == [0, 3]
        assert live.stats()['delta_vectors'] == 1
        live.submit_delete(0, operation_id='delete-again', expected_revision=2)
        live.publish()
        assert live.stats()['delta_vectors'] == 0
        assert search(live)[2]['dense_ids'] == [3]
        with t._lease() as c:
            assert _text_bmw.state(c)['documents'] == 1
            assert c.execute('SELECT count(*) FROM live_vectors').fetchone()[0] == 0


def test_bound_admission_fifo_pending_and_drain(corpus):
    with opened(corpus, max_pending=2, max_batch=1, max_delta_vectors=1,
                max_shadow_assignments=2) as live:
        live.submit_upsert(0, 'new', vector(), operation_id='one')
        with pytest.raises(LiveBackpressure):
            live.submit_upsert(1, 'new', vector(), operation_id='shadows')
        with pytest.raises(LiveBackpressure):
            live.submit_upsert(5, 'new', vector(), operation_id='delta')
        live.submit_delete(0, operation_id='two')
        with pytest.raises(LiveBackpressure):
            live.submit_delete(800, operation_id='queue')
        assert live.publish() == 1
        assert live.stats()['delta_vectors'] == 1
        assert live.publish() == 2
        assert live.stats()['delta_vectors'] == 0
        live.submit_upsert(5, 'new', vector(), operation_id='delta')
        live.publish()
        assert live.stats()['delta_vectors'] == 1
        assert live.stats()['accepted_seq'] == 3


def test_no_direct_writers_old_handles_new_handles_closed_coordinator(corpus):
    t, q = corpus
    with TextIndex(t.path) as other:
        with opened(corpus) as live:
            for handle in (t, other):
                with pytest.raises(RuntimeError, match='managed'):
                    handle.upsert(9, 'bypass')
                with pytest.raises(RuntimeError, match='managed'):
                    handle.delete(0)
            with TextIndex(t.path) as reopened:
                assert reopened.search('old')[0]
                with pytest.raises(RuntimeError, match='managed'):
                    reopened.upsert(9, 'bypass')
            with pytest.raises(RuntimeError, match='owns'):
                LiveHybridIndex(other, q, start_worker=False)
        with pytest.raises(RuntimeError, match='managed'):
            other.delete(0)
        with pytest.raises(RuntimeError, match='closed'):
            live.stats()


def test_failure_rolls_back_every_store_and_is_not_hidden(corpus, monkeypatch):
    t, q = corpus
    with opened(corpus) as live:
        before = search(live)
        live.submit_upsert(0, 'brand new', vector(0, 1), {'date': 20}, operation_id='pending')
        monkeypatch.setattr(_text_bmw, 'finish_update', lambda *args: (_ for _ in ()).throw(OSError('injected disk error')))
        with pytest.raises(OSError, match='injected'):
            live.publish()
        state = live.stats()
        assert state['error'] and state['pending'] == 1 and state['visible_seq'] == 0
        assert state['shadow_assignments'] == state['delta_vectors'] == 0
        assert search(live)[:2] == before[:2]
        with pytest.raises(RuntimeError, match='publication failed'):
            live.wait_visible(1, 0)
        with pytest.raises(RuntimeError, match='publication failed'):
            live.submit_delete(0, operation_id='after-failure')
    with LiveHybridIndex(t, q, start_worker=False) as live:
        assert live.stats()['error']


def test_snapshot_stays_complete_during_publication(corpus):
    t, q = corpus
    with opened(corpus) as live:
        entered, release = threading.Event(), threading.Event()
        def block():
            entered.set()
            assert release.wait(5)
        q.before_search = block
        output = []
        reader = threading.Thread(target=lambda: output.append(search(live)))
        reader.start()
        assert entered.wait(5)
        live.submit_delete(0, operation_id='deleted')
        live.publish()
        release.set()
        reader.join(5)
        assert not reader.is_alive()
        assert output[0][2]['visible_seq'] == 0
        assert 0 in output[0][2]['dense_ids'] and 0 in output[0][2]['lexical_ids']
        q.before_search = None
        new = search(live)
        assert new[2]['visible_seq'] == 1
        assert 0 not in new[2]['dense_ids'] and 0 not in new[2]['lexical_ids']


def test_prepare_is_explicit_complete_id_binding_and_retry(corpus):
    t, q = corpus
    with LiveHybridIndex(t, q, start_worker=False) as live:
        with pytest.raises(RuntimeError, match='prepare_base'):
            live.submit_delete(0, operation_id='early')
        with pytest.raises(RuntimeError, match='prepare_base'):
            search(live)
        original = q.iter_assignments
        q.iter_assignments = lambda: iter([(0, 0, 0), (1, 0, 1), (9, 0, 2)])
        with pytest.raises(ValueError, match='IDs differ'):
            live.prepare_base()
        assert not live.stats()['base_ready']
        with t._lease() as c:
            assert c.execute('SELECT count(*) FROM live_base_assignments').fetchone()[0] == 0
        q.iter_assignments = original
        assert live.prepare_base()
        q.binding = 'changed'
        with pytest.raises(RuntimeError, match='binding changed'):
            search(live)


def test_metadata_only_skips_fts_body_and_rebuild(corpus, monkeypatch):
    t, q = corpus
    with opened(corpus) as live:
        monkeypatch.setattr(_text_bmw, 'rebuild', lambda *a, **kw: pytest.fail('full rebuild'))
        with t._lease() as c:
            old_body = c.execute('SELECT body FROM documents WHERE id=0').fetchone()[0]
        statements = []
        t._writer.set_trace_callback(statements.append)
        live.submit_upsert(0, old_body, vector(), {'group': 'new', 'date': 99}, operation_id='metadata')
        live.publish()
        t._writer.set_trace_callback(None)
        assert t.stats()['block_max_projection']['last_update']['blocks_written'] == 0
        assert search(live, where={'group': 'new', 'date': {'gt': 90}})[2]['dense_ids'] == [0]
        assert not any("INSERT INTO 'main'.'postings_data'" in sql for sql in statements)


def test_worker_full_batches_and_age_target(corpus):
    t, q = corpus
    with LiveHybridIndex(t, q, max_batch=2) as live:
        live.prepare_base()
        one = live.submit_delete(0, operation_id='first')
        assert not live.wait_visible(one.sequence, timeout=.03)
        two = live.submit_delete(1, operation_id='second')
        assert live.wait_visible(two.sequence, timeout=5)
        three = live.submit_delete(2, operation_id='tail')
        # Age the durable record, without shortening the public 60-second rule.
        with t._lease(True, _live_token=live._token) as c:
            c.execute('UPDATE live_operations SET accepted_at=accepted_at-61 WHERE seq=?', (three.sequence,))
        live._wake.set()
        assert live.wait_visible(three.sequence, timeout=5)
        state = live.stats()
        assert state['worker_native_id'] is not None and state['pending'] == 0


def test_pending_survives_close_and_worker_reopen(corpus):
    t, q = corpus
    with opened(corpus, max_batch=1) as live:
        receipt = live.submit_upsert(7, 'fresh', vector(), operation_id='queued')
        assert not receipt.visible
    with LiveHybridIndex(t, q, max_batch=1) as reopened:
        assert reopened.wait_visible(receipt.sequence, 5)
        assert reopened.stats()['pending'] == 0
        assert 7 in search(reopened)[2]['dense_ids']


def test_invalid_inputs_rejected_without_acceptance(corpus):
    with opened(corpus) as live:
        with pytest.raises(ValueError):
            live.submit_upsert(5, 'fresh', vector(0, 0), operation_id='zero')
        with pytest.raises(ValueError):
            live.submit_delete(0, operation_id='')
        with pytest.raises(ValueError):
            live.submit_delete(0, operation_id='rev', expected_revision=-1)
        with pytest.raises(ValueError):
            live.wait_visible(1, 0)
        assert live.stats()['accepted_seq'] == 0


def test_process_death_acceptance_and_midpublication(tmp_path):
    # Independent subprocess really exits after durable acceptance, then inside
    # the publication transaction; neither path may publish half a mutation.
    path = tmp_path/'process.db'
    with TextIndex(path) as t:
        t.upsert(0, 'old')
        t.rebuild_block_max()
    prelude = '''
import os,sys
sys.path.insert(0, 'tests')
from test_live_hybrid import FakeVectors,vector
from fissiondb import TextIndex,LiveHybridIndex,_text_bmw
with TextIndex(sys.argv[1]) as t:
 q=FakeVectors({0:vector()},1)
 with LiveHybridIndex(t,q,start_worker=False) as live:
  live.prepare_base()
'''
    accepted = prelude + "  live.submit_upsert(0,'new',vector(0,1),operation_id='accepted')\n  os._exit(17)\n"
    assert subprocess.run([sys.executable, '-c', accepted, str(path)]).returncode == 17
    interrupted = prelude + "  _text_bmw.finish_update=lambda *a:os._exit(19)\n  live.publish()\n"
    assert subprocess.run([sys.executable, '-c', interrupted, str(path)]).returncode == 19
    with TextIndex(path) as t:
        q = FakeVectors({0:vector()}, 1)
        with LiveHybridIndex(t, q, start_worker=False) as live:
            assert live.stats()['pending'] == 1 and live.stats()['visible_seq'] == 0
            assert t.search('old')[0] == [0]
            assert t.search('new')[0] == []
            live.publish()
            assert t.search('new')[0] == [0]
            assert live.stats()['visible_seq'] == 1


def test_prepublish_precondition_does_not_poison_coordinator(corpus):
    t, q = corpus
    with LiveHybridIndex(t, q, start_worker=False) as live:
        with pytest.raises(RuntimeError, match='prepare_base'):
            live.publish()
        assert live.stats()['error'] is None
        assert live.prepare_base()
        assert live.publish() == 0


def test_close_waits_for_snapshot_and_releases_ownership(corpus):
    t, q = corpus
    live = opened(corpus)
    entered, release, closed = threading.Event(), threading.Event(), threading.Event()
    def block():
        entered.set()
        assert release.wait(5)
    q.before_search = block
    results = []
    reader = threading.Thread(target=lambda: results.append(search(live)))
    reader.start()
    assert entered.wait(5)
    closer = threading.Thread(target=lambda: (live.close(), closed.set()))
    closer.start()
    assert not closed.wait(.03)
    with pytest.raises(RuntimeError, match='owns'):
        LiveHybridIndex(t, q, start_worker=False)
    release.set()
    reader.join(5)
    closer.join(5)
    assert results and closed.is_set()
    q.before_search = None
    with LiveHybridIndex(t, q, start_worker=False) as reopened:
        assert search(reopened)[2]['visible_seq'] == 0


def test_persisted_limits_binding_and_owner_lock_across_process(corpus):
    t, q = corpus
    with opened(corpus) as live:
        code = '''
import sys
from fissiondb import TextIndex
with TextIndex(sys.argv[1]) as t:
 try:t.delete(0)
 except RuntimeError as e:
  assert 'managed' in str(e)
 else:raise AssertionError('uncoordinated writer was accepted')
'''
        subprocess.run([sys.executable, '-c', code, str(t.path)], check=True)
    with pytest.raises(ValueError, match='limits differ'):
        LiveHybridIndex(t, q, start_worker=False, max_pending=2)
    assert t._live_token is None
    with LiveHybridIndex(t, q, start_worker=False) as reopened:
        assert reopened.stats()['base_ready']


def test_worker_drains_tail_after_full_batch_without_another_deadline(corpus):
    t, q = corpus
    with opened(corpus, max_batch=2) as live:
        for i in range(5):
            live.submit_delete(i, operation_id=f'queued-{i}')
    with LiveHybridIndex(t, q, max_batch=2) as live:
        assert live.wait_visible(5, 5)
        assert live.stats()['pending'] == 0


def test_ordered_metadata_key_order_does_not_change_idempotency(tmp_path):
    with TextIndex(tmp_path/'ordered.db', ordered_fields={'a': 'int64', 'z': 'float64'}) as t:
        t.upsert(0, 'old', {'a': 1, 'z': 1.5})
        q = FakeVectors({0: vector()}, t.stats()['generation'], ordered_fields=t.ordered_fields)
        with LiveHybridIndex(t, q, start_worker=False) as live:
            live.prepare_base()
            first = live.submit_upsert(0, 'new', vector(), {'a': 2, 'z': 3.5}, operation_id='same')
            again = live.submit_upsert(0, 'new', vector(), {'z': 3.5, 'a': 2}, operation_id='same')
            assert first == again


@pytest.mark.parametrize('where', [None, {'group': 'old'}, {'date': {'gte': 0}},
                                   {'group': 'old', 'date': {'gte': 0, 'lt': 256}}])
def test_empty_delta_filters_only_scan_delta_with_bounded_vm_work(tmp_path, where):
    """Capture public search SQL, reject corpus scans and bound actual VM work.

    A previous JOIN let SQLite start from documents. The delta was empty but
    each metadata predicate was evaluated on every immutable document. The VM
    budget below is independent of machine speed and includes transaction exit.
    """
    with TextIndex(tmp_path/'empty-delta.db', cache_bytes=1024**2, readers=2,
                   ordered_fields={'date': 'int64'}) as t:
        shared_vector = vector()
        docs = {i: shared_vector for i in range(256)}
        metadata = {i: {'group': 'old', 'date': i} for i in docs}
        t.upsert_batch((i, 'old common', metadata[i]) for i in docs)
        t.rebuild_block_max()
        q = FakeVectors(docs, t.stats()['generation'], metadata, t.ordered_fields)
        with LiveHybridIndex(t, q, start_worker=False) as live:
            live.prepare_base()
            statements = []
            vm_steps = [0]
            def budget():
                vm_steps[0] += 1
                return vm_steps[0] > 128
            for connection in t._connections:
                def trace(statement, connection=connection):
                    if statement.startswith('SELECT ') and 'FROM live_vectors' in statement:
                        statements.append(statement)
                        connection.set_progress_handler(budget, 1)
                connection.set_trace_callback(trace)
            try:
                result = live.search(vector(), '', top_k=10, rank_window=10, where=where)
            finally:
                for connection in t._connections:
                    connection.set_trace_callback(None)
                    connection.set_progress_handler(None, 0)
            assert result[2]['delta_scored'] == 0
            assert len(statements) == 1 and 0 < vm_steps[0] <= 128
            # EXPLAIN the actual parameter-expanded statement emitted above,
            # not a second manually reconstructed query.
            with t._lease() as c:
                plan = c.execute('EXPLAIN QUERY PLAN ' + statements[0]).fetchall()
            assert 'documents' not in statements[0]
            assert any('SCAN postings' in row[3] for row in plan)
            assert all('SCAN documents' not in row[3] and 'SEARCH documents' not in row[3] for row in plan)
            assert not any('SCAN m' in row[3] or 'SCAN ov' in row[3] for row in plan)


@pytest.mark.parametrize('worker', [False, True])
def test_parallel_sessions_keep_complete_snapshots_without_blocking_writer(corpus, worker, monkeypatch):
    t, q = corpus
    with LiveHybridIndex(t, q, start_worker=worker, max_batch=1, query_sessions=t.readers) as live:
        live.prepare_base()
        baseline = search(live)
        barrier = threading.Barrier(t.readers+1)
        release, committed = threading.Event(), threading.Event()
        used, outputs, errors = set(), [], []
        for session in [q, *live._owned_queries]:
            def block(session=session):
                used.add(id(session))
                barrier.wait(timeout=5)
                assert release.wait(5)
            session.before_search = block
        original = t._commit
        def commit(c, staged=None):
            original(c, staged)
            committed.set()
        monkeypatch.setattr(t, '_commit', commit)
        def reader():
            try:
                outputs.append(search(live))
            except BaseException as exc:
                errors.append(exc)
        threads = [threading.Thread(target=reader) for _ in range(t.readers)]
        for thread in threads:
            thread.start()
        try:
            barrier.wait(timeout=5)
            assert len(used) == t.readers
            assert t._pool.empty()  # Every SQLite reader is pinned at generation 0.
            receipt = live.submit_delete(0, operation_id='parallel-delete')
            if not worker:
                assert live.publish() == receipt.sequence
            assert committed.wait(5)  # Must not need one of the occupied readers.
        finally:
            release.set()
            for thread in threads:
                thread.join(5)
            for session in [q, *live._owned_queries]:
                session.before_search = None
        assert not errors and len(outputs) == t.readers
        assert all(not thread.is_alive() for thread in threads)
        assert all(row[:2] == baseline[:2] and row[2]['visible_seq'] == 0 for row in outputs)
        following = search(live)
        assert following[2]['visible_seq'] == receipt.sequence
        assert 0 not in following[2]['dense_ids'] and 0 not in following[2]['lexical_ids']
        assert following[2]['query_sessions'] == t.readers
        assert all(0 <= row[2]['session_wait_ms'] <= row[2]['total_ms'] for row in outputs)
        state = live.stats()
        assert state['active_query_sessions'] == state['waiting_queries'] == 0
        assert state['max_concurrent_shadow_buffer_bytes'] == t.readers*4194304*8
        assert all(session.docs is q.docs for session in live._owned_queries)


def test_session_admission_is_fifo_and_waits_before_taking_sqlite_reader(corpus):
    t, q = corpus
    with opened(corpus) as live:
        events = [threading.Event() for _ in range(4)]
        entered = [threading.Event() for _ in range(4)]
        order, errors, results = [], [], []
        def block():
            number = int(threading.current_thread().name)
            order.append(number)
            entered[number].set()
            assert events[number].wait(5)
        q.before_search = block
        def reader():
            try:
                results.append(search(live))
            except BaseException as exc:
                errors.append(exc)
        threads = [threading.Thread(target=reader, name=str(i)) for i in range(4)]
        threads[0].start()
        try:
            assert entered[0].wait(5)
            for i in range(1, 4):
                threads[i].start()
                with live._condition:
                    assert live._condition.wait_for(lambda: len(live._query_waiters) == i, timeout=5)
                assert t._pool.qsize() == t.readers-1
            assert live.stats()['waiting_queries'] == 3
            for i in range(4):
                assert entered[i].wait(5)
                events[i].set()
        finally:
            for event in events:
                event.set()
            for thread in threads:
                if thread.ident is not None:
                    thread.join(5)
            q.before_search = None
        assert not errors and len(results) == 4 and order == [0, 1, 2, 3]
        assert all(row[:2] == results[0][:2] for row in results)
        assert live.stats()['waiting_queries'] == 0


def test_session_failure_releases_slot_and_changes_no_generation(corpus):
    t, q = corpus
    with opened(corpus, query_sessions=2) as live:
        before = live.stats()['generation']
        fail = [True]
        def once():
            if fail[0]:
                fail[0] = False
                raise ValueError('injected query failure')
        q.before_search = once
        with pytest.raises(ValueError, match='injected query'):
            search(live)
        assert search(live)[0]
        assert search(live)[0]
        assert live.stats()['generation'] == before
        assert live.stats()['active_query_sessions'] == live.stats()['waiting_queries'] == 0
        assert live.stats()['error'] is None


def test_close_cancels_queued_search_waits_active_and_closes_only_owned_forks(corpus):
    t, q = corpus
    live = opened(corpus, query_sessions=2)
    barrier = threading.Barrier(3)
    release, closed = threading.Event(), threading.Event()
    outputs, errors = [], []
    for session in [q, *live._owned_queries]:
        def block():
            barrier.wait(timeout=5)
            assert release.wait(5)
        session.before_search = block
    owned = list(live._owned_queries)
    def reader():
        try:
            outputs.append(search(live))
        except BaseException as exc:
            errors.append(exc)
    threads = [threading.Thread(target=reader) for _ in range(3)]
    for thread in threads[:2]:
        thread.start()
    closer = None
    try:
        barrier.wait(timeout=5)
        threads[2].start()
        with live._condition:
            assert live._condition.wait_for(lambda: len(live._query_waiters) == 1, timeout=5)
        closer = threading.Thread(target=lambda: (live.close(), closed.set()))
        closer.start()
        threads[2].join(5)
        assert not threads[2].is_alive()
        assert len(errors) == 1 and 'closed' in str(errors[0])
        assert not closed.is_set() and not any(session.closed for session in owned)
    finally:
        release.set()
        for thread in threads:
            if thread.ident is not None:
                thread.join(5)
        if closer is not None:
            closer.join(5)
        live.close()
        q.before_search = None
    assert len(outputs) == 2 and closed.is_set()
    assert all(session.closed for session in owned) and not q.closed
    with LiveHybridIndex(t, q, start_worker=False) as reopened:
        assert search(reopened)[0]


def test_fork_failure_releases_new_sessions_and_does_not_claim_database(corpus, monkeypatch):
    t, q = corpus
    fork = q.fork
    def fail_second():
        if q.forks:
            raise MemoryError('cannot allocate query scratch')
        return fork()
    monkeypatch.setattr(q, 'fork', fail_second)
    with pytest.raises(MemoryError, match='scratch'):
        LiveHybridIndex(t, q, start_worker=False, query_sessions=3)
    assert len(q.forks) == 1 and q.forks[0].closed and not q.closed
    assert t._live_token is None
    with t._lease() as c:
        assert c.execute("SELECT value FROM config WHERE key='live_hybrid_owner'").fetchone() is None
    t.upsert(0, 'ordinary writer still permitted')


def test_query_session_capacity_runtime_only_and_invalid_forks_rejected(corpus, monkeypatch):
    t, q = corpus
    with pytest.raises(ValueError, match='query_sessions'):
        LiveHybridIndex(t, q, query_sessions=t.readers+1, start_worker=False)
    with monkeypatch.context() as patch:
        patch.setattr(q, 'fork', lambda: q)
        with pytest.raises(ValueError, match='distinct'):
            LiveHybridIndex(t, q, query_sessions=2, start_worker=False)
        assert not q.closed
    with opened(corpus, query_sessions=3) as live:
        assert live.stats()['query_sessions'] == 3
    assert all(session.closed for session in q.forks)
    with LiveHybridIndex(t, q, query_sessions=1, start_worker=False) as live:
        assert live.stats()['query_sessions'] == 1
        assert search(live)[0]
