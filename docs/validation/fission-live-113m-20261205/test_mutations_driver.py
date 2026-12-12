"""Pure in-memory state/oracle checks; no native handles or corpus reads."""
import json

import numpy as np
import pytest

import mutations


class Sources:
    def metadata(self, first, count=1):
        return [{'bench_group2':'g0','published_at':100} for _ in range(count)]

    def vectors(self, first, count):
        return np.tile(np.array([[1.,0.]],np.float32),(count,1))


@pytest.fixture
def audit(tmp_path, monkeypatch):
    monkeypatch.setattr(mutations,'WORK',tmp_path)
    monkeypatch.setattr(mutations,'OUTPUT',tmp_path)
    monkeypatch.setitem(mutations.CONFIG,'corpus_count',200)
    np.savez(tmp_path/'live-oracle.npz',ids=np.array([200],np.uint32),
        scores=np.ones((80,1),np.float32),eligible=np.ones((80,1),bool),
        allocated_live=np.array(131072),base_n=np.array(200))
    truth = {'ids':np.tile(np.arange(100,dtype=np.uint32),(1,80,1)),
             'scores':np.ones((1,80,100),np.float32),'eligible_counts':np.full((1,80),200),
             'normalized_queries':np.tile([1.,0.],(80,1))}
    cases = [{'where':{'bench_group2':'g0','published_at':{'gte':100,'lt':200}}}]*80
    initial = {'allocated_count':131272,'deleted_count':0,'journal_bytes':64}
    obj = mutations.Audit(initial,Sources(),truth,cases)
    obj.add({'sequence':1,'operation':'metadata','doc_id':0,'start_ns':10,'ack_ns':20,
        'metadata':{'bench_group2':'g1','published_at':100},'vector':{'file':'unused.npy'},
        'snapshot':{'allocated_count':131272,'deleted_count':0,'journal_bytes':80}})
    obj.add({'sequence':2,'operation':'delete','doc_id':1,'start_ns':30,'ack_ns':40,
        'metadata':None,'snapshot':{'allocated_count':131272,'deleted_count':1,'journal_bytes':96}})
    obj.add({'sequence':3,'operation':'delete','doc_id':1,'start_ns':50,'ack_ns':60,
        'metadata':None,'snapshot':{'allocated_count':131272,'deleted_count':1,'journal_bytes':96}})
    return obj


def test_snapshot_epoch_does_not_use_future_repeat_delete_with_same_journal_boundary(audit):
    raw = {'ordinal':0,'query_id':'mock','start_ns':45,'end_ns':46,
        'ids':list(range(2,12)),'scores':[1.]*10,
        'stats':{'snapshot':{'count':131272,'deleted_count':1,'journal_bytes':96,'filter_cardinality':199}}}
    assert audit.epoch(raw) == 2
    proof = audit.check(raw)
    assert proof['epoch'] == 2 and proof['recall10'] == 1
    assert proof['oracle']['unmodified_base_top100_survivors'] == 98
    assert audit.ledger.at(0,1).vector_revision == 'initial:0'


def test_snapshot_must_match_count_journal_time_and_cardinality(audit):
    raw = {'ordinal':0,'query_id':'mock','start_ns':45,'end_ns':46,
        'ids':list(range(2,12)),'scores':[1.]*10,
        'stats':{'snapshot':{'count':131272,'deleted_count':1,'journal_bytes':96,'filter_cardinality':198}}}
    with pytest.raises(AssertionError):
        audit.check(raw)
    raw['stats']['snapshot']['journal_bytes'] = 999
    with pytest.raises(AssertionError,match='Unknown'):
        audit.epoch(raw)


def test_old_category_or_deleted_result_is_rejected_after_ack(audit):
    for stale in (0,1):
        raw = {'ordinal':0,'query_id':'mock','start_ns':45,'end_ns':46,
            'ids':[stale,*range(2,11)],'scores':[1.]*10,
            'stats':{'snapshot':{'count':131272,'deleted_count':1,'journal_bytes':96,'filter_cardinality':199}}}
        with pytest.raises(AssertionError):
            audit.check(raw)


def test_native_base_normalization_is_distinct_from_initial_live_normalization(audit):
    calls = []
    class DifferentNativeNormalizer:
        def __call__(self, value):
            calls.append(value.copy())
            return value*np.float32(.25)
    audit.normalizer = DifferentNativeNormalizer()
    # Force deliberately distinct outputs so accidental reuse of either path
    # for the other storage format cannot pass this routing test.
    np.testing.assert_array_equal(audit.vector(0,audit.initial_state(0)),[.25,0.])
    np.testing.assert_array_equal(audit.vector(200,audit.initial_state(200)),[1.,0.])
    assert len(calls) == 1 and calls[0].dtype == np.float32
