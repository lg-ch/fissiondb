"""Offline consolidation preserves IDs/history and renews bounded live capacity."""
import hashlib
import json
import sqlite3

import numpy as np
import pytest

from fissiondb.collection import Collection
from fissiondb.collection_compact import compact
from fissiondb.collection_backup import create, restore
from fissiondb.live_hybrid import LiveBackpressure, LiveConflict
from fissiondb.mapping import IndexMapping


def schema(dim=128):
    return IndexMapping(dim,'compaction-test',{'body':'text','category':'keyword',
        'unused':'keyword','revision':'int64','price':'float64','date':'timestamp','enabled':'boolean'})


def vector(dim=128, angle=0):
    v=np.zeros(dim,dtype='f4');v[0]=np.cos(angle);v[1]=np.sin(angle);return v


def document(category='a', revision=2**53+1, price=-1.25, date=-1, enabled=False):
    return dict(body='sharedtoken',category=category,revision=revision,price=price,date=date,enabled=enabled)


def hashes(root):
    return {str(p.relative_to(root)):hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob('*') if p.is_file() and not p.name.endswith('-shm')}


def check_zero_delta(c):
    state=c.live.stats()
    assert state['pending']==state['accepted_delta']==state['delta_vectors']==0
    assert state['accepted_shadows']==state['shadow_assignments']==0


def test_consolidation_preserves_metadata_vectors_ids_history_and_source(tmp_path):
    source=tmp_path/'source'
    with Collection.create(source,schema(),start_worker=False) as c:
        first=c.upsert(1,vector(),document(),operation_id='one')
        removed=c.upsert(5,vector(angle=1),document('deleted'),operation_id='five')
        c.upsert(9,vector(angle=2),document('b',2**53+2,1.0000000000000002,0,True),operation_id='nine')
        c.publish()
        second=c.upsert(1,vector(angle=.2),document('updated'),operation_id='update',expected_revision=first.revision)
        deleted=c.delete(5,operation_id='delete',expected_revision=removed.revision)
        c.publish()
        expected_docs=c.documents()
        expected_vectors={i:c.get_vector(i) for i in (1,9)}
        expected_state=c.live.stats()
    before=hashes(source)
    result=compact(source,tmp_path/'result',anchors=2)
    assert hashes(source)==before
    assert (result/'base.f16bin').stat().st_size==8+10*128*2
    record=json.loads((result/'compaction.json').read_text())
    assert (record['active_documents'],record['addressable_rows'],record['anchors'])==(2,10,2)
    with sqlite3.connect(result/'text.db') as db:
        assert db.execute("SELECT value FROM config WHERE key='live_hybrid_owner'").fetchone()==('2',)
        assert set(r[0] for r in db.execute('SELECT DISTINCT doc_id FROM live_base_assignments'))=={1,9}
        assert list(db.execute('SELECT accepted_exists,base_count FROM live_revisions'))==[(0,-1)]*3
    with Collection(result,start_worker=False) as c:
        assert c.count==2
        assert c.documents()==expected_docs
        check_zero_delta(c)
        for key in ('accepted_seq','visible_seq','generation'):
            assert c.live.stats()[key]==expected_state[key]
        for i in (1,9): np.testing.assert_array_equal(c.get_vector(i),expected_vectors[i])
        assert c.search(vector())[0]==[1,9]
        conditions=[({'revision':{'eq':2**53+1}},[1]),({'date':{'lt':0}},[1]),
            ({'price':{'gt':1.0}},[9]),({'enabled':False},[1]),({'category':'updated'},[1]),
            ({'category':{'exists':True}},[1,9]),({'unused':{'exists':True}},[])]
        for mode in ('vector','text','hybrid'):
            for where,want in conditions:
                got=c.search(vector() if mode!='text' else None,'sharedtoken' if mode!='vector' else None,
                             mode=mode,where=where)[0]
                assert set(got)==set(want),(mode,where,got)
        replay=c.upsert(1,vector(),document(),operation_id='one')
        assert replay.sequence==first.sequence and replay.revision==first.revision and replay.visible
        assert c.documents()==expected_docs
        with pytest.raises(LiveConflict):
            c.upsert(1,vector(angle=.4),document(),operation_id='one')
        with pytest.raises(LiveConflict):
            c.delete(1,operation_id='stale',expected_revision=first.revision)
        assert c.delete(5,operation_id='delete',expected_revision=removed.revision).sequence==deleted.sequence
        changed=c.upsert(1,vector(angle=.8),document('again'),operation_id='next',expected_revision=second.revision)
        assert changed.revision==second.revision+1
        state=c.live.stats(); assert state['accepted_delta']==1 and state['accepted_shadows']>0
        shadows=state['accepted_shadows']
        c.upsert(1,vector(angle=.9),document('again2'),operation_id='next2',expected_revision=changed.revision)
        assert c.live.stats()['accepted_delta']==1 and c.live.stats()['accepted_shadows']==shadows
        c.publish()
        assert c.search(vector(),where={'category':'updated'})[0]==[]
        assert c.search(vector(),where={'category':'again2'})[0]==[1]
    assert hashes(source)==before
    second_base=compact(result,tmp_path/'result-again')
    with Collection(second_base,start_worker=False) as c:
        check_zero_delta(c)
        assert c.search(vector(),where={'category':'again2'})[0]==[1]
    snapshot=create(second_base,tmp_path/'snapshot')
    restored=restore(snapshot,tmp_path/'restored')
    with Collection(restored,start_worker=False) as c:
        check_zero_delta(c)
        c.delete(1,operation_id='after-restore',expected_revision=changed.revision+1)
        c.publish()
        assert c.search(vector())[0]==[9]


@pytest.mark.parametrize('dim',[7,128,768,1024])
@pytest.mark.parametrize('count',[0,1])
def test_empty_and_single_document_native_formats(tmp_path,dim,count):
    source=tmp_path/'source'
    with Collection.create(source,schema(dim),start_worker=False) as c:
        if count:
            c.upsert(3,vector(dim),document(),operation_id='insert');c.publish()
    target=compact(source,tmp_path/'target')
    with Collection(target,start_worker=False) as c:
        assert c.count==count
        assert c.search(vector(dim))[0]==([3] if count else [])
        assert c.search(vector(dim),where={'unused':{'exists':True}})[0]==[]
        check_zero_delta(c)
        c.upsert(3,vector(dim,1),document('new'),operation_id='next');c.publish()
        assert c.search(vector(dim),where={'category':'new'})[0]==[3]


def test_compaction_restores_capacity_and_reserves_each_base_once(tmp_path):
    source=tmp_path/'source'
    with Collection.create(source,schema(),start_worker=False,max_delta_vectors=2,max_shadow_assignments=8) as c:
        for i in (0,1): c.upsert(i,vector(angle=i),document(),operation_id=str(i))
        c.publish()
        with pytest.raises(LiveBackpressure): c.upsert(2,vector(),document(),operation_id='full')
    target=compact(source,tmp_path/'target')
    with Collection(target,start_worker=False) as c:
        check_zero_delta(c)
        c.upsert(0,vector(angle=.1),document(),operation_id='u1')
        reserved=c.live.stats()['accepted_shadows']
        c.delete(0,operation_id='d1')
        assert c.live.stats()['accepted_delta']==0
        assert c.live.stats()['accepted_shadows']==reserved
        c.upsert(0,vector(angle=.2),document(),operation_id='u2')
        c.upsert(2,vector(angle=.3),document(),operation_id='new')
        with pytest.raises(LiveBackpressure): c.upsert(3,vector(),document(),operation_id='full-again')
        c.publish()
        assert c.count==3 and set(c.search(vector())[0])=={0,1,2}
        assert c.live.stats()['shadow_assignments']==reserved


def test_compaction_refuses_active_pending_sparse_unknown_and_existing(tmp_path):
    source=tmp_path/'source'
    with Collection.create(source,schema(),start_worker=False) as c:
        with pytest.raises(RuntimeError,match='Close'):
            compact(source,tmp_path/'active')
        assert not (tmp_path/'active').exists()
        c.upsert(10000,vector(),document(),operation_id='sparse')
    with pytest.raises(RuntimeError,match='Publish'):
        compact(source,tmp_path/'pending')
    assert not (tmp_path/'pending').exists()
    with Collection(source,start_worker=False) as c: c.publish()
    with pytest.raises(ValueError,match='Sparse'):
        compact(source,tmp_path/'sparse')
    assert not (tmp_path/'sparse').exists()
    with Collection(source,start_worker=False) as c: c.delete(10000,operation_id='remove');c.publish()
    with pytest.raises(ValueError,match='independent'):
        compact(source,source/'nested')
    assert not (source/'nested').exists()
    dest=tmp_path/'exists';dest.mkdir()
    with pytest.raises(FileExistsError): compact(source,dest)
    with sqlite3.connect(source/'text.db') as db:
        db.execute("UPDATE config SET value='999' WHERE key='live_hybrid_owner'")
    with pytest.raises(ValueError,match='Unsupported'):
        compact(source,tmp_path/'unknown')
    assert not (tmp_path/'unknown').exists()


def test_failed_consolidation_leaves_source_intact_and_output_unpublished(tmp_path,monkeypatch):
    import fissiondb.collection_compact as implementation
    source=tmp_path/'source'
    with Collection.create(source,schema(),start_worker=False) as c:
        c.upsert(1,vector(),document(),operation_id='one');c.publish()
    before=hashes(source)
    def fail(*args): raise OSError('injected build failure')
    monkeypatch.setattr(implementation,'_native_build',fail)
    with pytest.raises(OSError,match='injected'):
        compact(source,tmp_path/'failed')
    assert hashes(source)==before
    assert not (tmp_path/'failed/collection.json').exists()
    with Collection(source,start_worker=False) as c:
        assert c.search(vector())[0]==[1]


def test_compaction_rejects_changed_binding_before_destination(tmp_path):
    source=tmp_path/'source'
    with Collection.create(source,schema(),start_worker=False): pass
    with sqlite3.connect(source/'text.db') as db:
        db.execute("UPDATE live_state SET binding='{}'")
    with pytest.raises(ValueError,match='Immutable binding'):
        compact(source,tmp_path/'bad-binding')
    assert not (tmp_path/'bad-binding').exists()


def test_category_dictionary_budget_is_checked_while_streaming(tmp_path):
    from fissiondb.collection_compact import _category_values
    with sqlite3.connect(':memory:') as db:
        db.execute('CREATE TABLE metadata (key TEXT)')
        db.executemany('INSERT INTO metadata VALUES (?)',[('category='+value,) for value in ('a','b','c')])
        with pytest.raises(ValueError,match='32 MiB'):
            _category_values(db,'category','keyword',8)
        assert _category_values(db,'category','keyword',100)==['a','b','c']
