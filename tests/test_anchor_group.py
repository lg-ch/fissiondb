"""Global bounds, native CRUD and union ranking for local multi-index search."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
import threading
import time

import numpy as np
import pytest

from fissiondb import AnchorIndex
from fissiondb.anchor_group import AnchorSearchGroup, ShardSearchError
from fissiondb.mapping import IndexMapping


class FakeIndex:
    def __init__(self, path, *, gate=None, failure=False, snapshot=True):
        self.directory = Path(path)
        self.live_dir = self.directory / 'live'
        self.dim = 4
        self.ordered_fields = {}
        self.default_nprobe = 8
        self.gate, self.failure, self.snapshot = gate, failure, snapshot
        self.lock = threading.Lock()
        self.current = self.peak = self.created = self.closed = self.calls = 0

    def context(self, **kwargs):
        index = self
        assert kwargs['threads'] == 1
        with index.lock:
            index.created += 1
        class Query:
            _handle = True
            def search(self, vector, **options):
                with index.lock:
                    index.current += 1
                    index.calls += 1
                    index.peak = max(index.peak, index.current)
                try:
                    if index.gate:
                        index.gate[0].set()
                        assert index.gate[1].wait(5)
                    if index.failure:
                        self._handle = False
                        raise OSError('injected I/O failure')
                    details = {'total_ms': 1.0}
                    if index.snapshot:
                        details['snapshot'] = dict(count=2, deleted_count=0,
                            journal_bytes=64, filter_cardinality=None)
                    return np.array([0, 1]), np.array([1., .5]), details
                finally:
                    with index.lock:
                        index.current -= 1
            def close(self):
                if self._handle:
                    self._handle = False
                    with index.lock:
                        index.closed += 1
        return Query()


def fake_group(tmp_path, count=2, **kwargs):
    indexes = {f'shard-{i}': FakeIndex(tmp_path/str(i)) for i in range(count)}
    mappings = {name: IndexMapping(4, 'test-model') for name in indexes}
    return indexes, AnchorSearchGroup(indexes, mappings=mappings, **kwargs)


def test_contexts_are_reused_bounded_and_evicted_on_budget_changes(tmp_path):
    indexes, group = fake_group(tmp_path, max_contexts=2, workers=1)
    with group:
        for _ in range(3):
            result = group.search([1, 0, 0, 0], top_k=2)
        assert result['complete'] and result['budget']['total_planned_probes'] == 16
        assert [(h['index'],h['id']) for h in result['hits']] == [('shard-0',0),('shard-1',0)]
        assert group.stats()['contexts']['created'] == 2
        assert group.stats()['contexts']['reused'] == 4
        group.search([1, 0, 0, 0], top_k=2, nprobe=4)
        assert group.stats()['contexts']['open'] == 2
        assert group.stats()['contexts']['evicted'] == 2
    assert sum(i.created for i in indexes.values()) == sum(i.closed for i in indexes.values())
    with pytest.raises(RuntimeError, match='closing or closed'):
        group.search([1, 0, 0, 0])


def test_global_admission_workers_and_close_drain(tmp_path):
    indexes, group = fake_group(tmp_path, count=4, max_requests=1, workers=2, max_contexts=2)
    release = threading.Event()
    for index in indexes.values():
        index.gate = (threading.Event(), release)
    with ThreadPoolExecutor(2) as pool:
        call = pool.submit(group.search, [1, 0, 0, 0], top_k=2)
        assert indexes['shard-0'].gate[0].wait(2)
        assert indexes['shard-1'].gate[0].wait(2)
        assert sum(i.current for i in indexes.values()) == 2
        assert not indexes['shard-2'].gate[0].is_set()
        with pytest.raises(BlockingIOError, match='capacity'):
            group.search([1, 0, 0, 0], top_k=2)
        close = pool.submit(group.close)
        time.sleep(.025)
        assert not close.done()
        release.set()
        assert call.result(timeout=5)['complete']
        close.result(timeout=5)
    assert group.stats()['contexts']['open'] == 0
    assert group.stats()['rejected'] == 1


def test_failed_shard_never_returns_partial_and_other_tasks_are_drained(tmp_path):
    indexes, group = fake_group(tmp_path, workers=2)
    indexes['shard-0'].failure = True
    with group:
        with pytest.raises(ShardSearchError) as failed:
            group.search([1, 0, 0, 0], top_k=2)
        assert set(failed.value.failures) == {'shard-0'}
        assert indexes['shard-1'].calls == 1
        assert all(i.current == 0 for i in indexes.values())
        indexes['shard-0'].failure = False
        assert group.search([1, 0, 0, 0], top_k=2)['complete']
        assert indexes['shard-0'].created == 2


def test_short_ann_page_needs_proof_of_exhaustion(tmp_path):
    indexes, group = fake_group(tmp_path)
    with group:
        assert len(group.search([1, 0, 0, 0], top_k=10)['hits']) == 4
        indexes['shard-1'].snapshot = False
        with pytest.raises(ShardSearchError, match='shard-1') as error:
            group.search([1, 0, 0, 0], top_k=10)
        assert 'rebuild the native library' in error.value.failures['shard-1']


def test_model_alias_and_filter_fail_before_dispatch(tmp_path):
    indexes, group = fake_group(tmp_path)
    with group:
        group.mappings['shard-1'] = IndexMapping(4, 'different-model')
        with pytest.raises(ValueError, match='incompatible'):
            group.search([1, 0, 0, 0])
        assert not any(i.created for i in indexes.values())
        assert group.search([1,0,0,0], pattern='shard-0', top_k=2)['complete']
        with pytest.raises(ValueError):
            group.search([1,0,0,0], pattern='shard-0', where={'unknown': 1})
    with pytest.raises(ValueError, match='replica'):
        AnchorSearchGroup({'a': indexes['shard-0'], 'b': indexes['shard-0']})


def test_multiple_callers_use_separate_contexts_without_exceeding_workers(tmp_path):
    indexes, group = fake_group(tmp_path, count=1, workers=2, max_requests=2, max_contexts=2)
    index = indexes['shard-0']
    release = threading.Event()
    index.gate = (threading.Event(), release)
    with group, ThreadPoolExecutor(2) as pool:
        a = pool.submit(group.search, [1,0,0,0], top_k=2)
        b = pool.submit(group.search, [1,0,0,0], top_k=2)
        deadline = time.monotonic() + 2
        while index.current != 2 and time.monotonic() < deadline:
            time.sleep(.005)
        try:
            assert index.current == index.peak == 2
        finally:
            release.set()
        assert a.result()['hits'] == b.result()['hits']


def test_real_shards_equal_merged_exact_filter_after_native_crud(tmp_path):
    """The exact <=4096 eligible path certifies union semantics, not ANN recall."""
    rng = np.random.default_rng(433)
    vectors = rng.normal(size=(192, 64)).astype('f4')
    mapping = IndexMapping(64, 'fixed-test-v1', {'category':'keyword', 'date':'timestamp'})
    metadata = [dict(category='yes' if i%3 else 'no', date=2**53+i) for i in range(len(vectors))]
    with ExitStack() as stack:
        merged = stack.enter_context(AnchorIndex.create(tmp_path/'merged',64,
            ordered_fields=mapping.ordered_fields,auto_pack_bytes=0))
        merged.insert_batch(vectors,metadata,group_commit=True)
        shards = {}
        for part in range(4):
            index = stack.enter_context(AnchorIndex.create(tmp_path/f'part-{part}',64,
                ordered_fields=mapping.ordered_fields,auto_pack_bytes=0))
            index.insert_batch(vectors[part*48:(part+1)*48],metadata[part*48:(part+1)*48],group_commit=True)
            shards[f'part-{part}'] = index
        group = stack.enter_context(AnchorSearchGroup(shards,
            mappings={name:mapping for name in shards},workers=2,max_requests=2,nprobe=32,rerank=64))
        query = stack.enter_context(merged.context(nprobe=32,rerank=64))
        where = {'category':'yes','date':{'gt':2**53+20,'lte':2**53+190}}
        for step in range(3):
            if step == 1:
                replacement = rng.normal(size=64).astype('f4')
                merged.update(70,replacement,dict(category='yes',date=2**53+60))
                shards['part-1'].update(22,replacement,dict(category='yes',date=2**53+60))
                merged.set_metadata(100,dict(category='no',date=2**53+100))
                shards['part-2'].set_metadata(4,dict(category='no',date=2**53+100))
            if step == 2:
                merged.delete(71);shards['part-1'].delete(23)
                merged.delete(71);shards['part-1'].delete(23)
            for q in vectors[[4,64,127,150]]:
                ids, scores, _ = query.search(q,top_k=10,where=where)
                result = group.search(q,top_k=10,where=where)
                global_ids = [int(hit['index'].split('-')[1])*48+hit['id'] for hit in result['hits']]
                assert global_ids == list(ids)
                np.testing.assert_allclose([h['score'] for h in result['hits']],scores,atol=1e-6)
        empty = group.search(vectors[0],where={'category':'absent'},top_k=10)
        assert empty['hits'] == [] and empty['complete']
        assert group.stats()['contexts']['reused'] >= 40
