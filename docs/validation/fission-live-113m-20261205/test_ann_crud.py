"""Broad ANN audit rules on pure fixtures; never opens an index or corpus."""
import numpy as np

from ann_crud import audit_returned_hits, classify_live_target, group_for, last_live_version
from mutation_audit import Change, Ledger, Mutation, State


def test_missing_target_is_distinct_from_full_window_numerical_ties():
    ids = list(range(100))
    assert classify_live_target(999,ids,[.8]*100,1)['outcome']=='missing_target'
    result = classify_live_target(999,ids,[1.]*100,1)
    assert result['outcome']=='inconclusive_ties' and not result['found']
    assert 'No exhaustive tie count' in result['limitation']
    assert classify_live_target(999,ids[:99],[1.]*99,1)['outcome']=='missing_target'


def test_target_presence_requires_current_self_score():
    assert classify_live_target(7,[7,8],[1.,.9],1)['outcome']=='found'
    assert classify_live_target(7,[7,8],[.8,.7],1)['outcome']=='self_score_mismatch'


def test_last_predelete_version_and_group_labels():
    old,updated = State('g0',100,'old'),State('g1',200,'updated')
    class Audit:
        ledger = Ledger(3,lambda _:old)
    obj = Audit()
    obj.ledger.append(Mutation(1,'update',1,2,(Change(0,old,updated),)))
    obj.ledger.append(Mutation(2,'delete',3,4,(Change(0,updated,None),)))
    obj.ledger.append(Mutation(3,'delete',5,6,(Change(0,None,None),)))
    assert last_live_version(obj,0,3)==updated
    assert last_live_version(obj,1,3)==old
    assert [group_for(i,100,200) for i in (0,100,200)]==['base','ingested_live','mutation_insert']


def test_every_hit_must_match_final_metadata_and_vector_and_broad_snapshot():
    valid = State('g0',100,'correct')
    wrong = State('g1',100,'wrong-category')
    class Audit:
        ledger = Ledger(4,lambda i:wrong if i==2 else valid)
        def vector(self,doc,version):
            return np.array([1.,0.],np.float32)
    obj = Audit()
    obj.ledger.append(Mutation(1,'delete',1,2,(Change(1,valid,None),)))
    case = {'where':{'bench_group2':'g0','published_at':{'gte':100,'lt':200}}}
    expected = {'allocated_count':4,'deleted_count':1,'journal_bytes':80}
    raw = {'ids':[0],'scores':[1.],
           'stats':{'snapshot':{'count':4,'deleted_count':1,'journal_bytes':80,'filter_cardinality':500001}}}
    assert not audit_returned_hits(obj,1,case,np.array([1.,0.]),raw,expected,500001)['errors']
    raw['ids'],raw['scores'] = [0,1,2],[.8,.7,.6]
    result = audit_returned_hits(obj,1,case,np.array([1.,0.]),raw,expected,500001)
    assert 'stale_or_incorrect_score:0' in result['errors']
    assert 'inadmissible_or_deleted_id:1' in result['errors']
    assert 'inadmissible_or_deleted_id:2' in result['errors']
    raw['stats']['snapshot']['filter_cardinality']=4096
    assert 'filter_cardinality_does_not_prove_broad_ann_route' in audit_returned_hits(
        obj,1,case,np.array([1.,0.]),raw,expected,4096)['errors']
