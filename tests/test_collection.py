"""Installed public Collection: typed lifecycle and bounded live publication.

These tests deliberately use fissiondb's packaged library resolver and public
classes. No experiment import, compiler invocation or monkeypatched native index
can hide a missing release component.
"""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sqlite3

import numpy as np
import pytest

from fissiondb.collection import Collection
from fissiondb.live_hybrid import LiveBackpressure, LiveConflict
from fissiondb.mapping import IndexMapping
from fissiondb.query import compile_query


def schema(dim=128):
    return IndexMapping(dim, 'collection-test-model', {
        'body': {'type': 'text', 'required': True}, 'category': 'keyword',
        'revision': 'int64', 'price': 'float64', 'published_at': 'timestamp',
        'enabled': 'boolean',
    })


def vector(dim=128, sign=1):
    result = np.zeros(dim, dtype='f4')
    result[0] = sign
    return result


def document(body='sharedtoken', category='a', revision=2**53+1, **kw):
    return dict(body=body, category=category, revision=revision, price=1.25,
                published_at='1969-12-31T23:59:59.999999Z', enabled=True, **kw)


@pytest.fixture
def collection(tmp_path):
    with Collection.create(tmp_path/'collection', schema(), start_worker=False,
                           query_sessions=2) as collection:
        yield collection


def ids(collection, *, mode='vector', where=None, top_k=10):
    return collection.search(vector=vector() if mode != 'text' else None,
        text='sharedtoken' if mode != 'vector' else None, mode=mode,
        where=where, top_k=top_k)[0]


def populate(collection):
    receipts = [collection.upsert(doc, vector(sign=sign), document(category=category),
        operation_id=f'initial-{doc}') for doc, sign, category in
        [(10,1,'a'), (20,-1,'a'), (30,1,'b')]]
    collection.publish()
    return receipts


def test_empty_collection_has_no_synthetic_document(collection):
    assert collection.count == 0
    assert collection.mapping.to_dict() == schema().to_dict()
    assert collection.dim == 128
    assert collection.live.stats()['base_ready']
    assert collection.documents() == {'rows': [], 'next_id': None}
    for mode in ('vector','text','hybrid'):
        assert ids(collection, mode=mode) == []
    with pytest.raises(KeyError):
        collection.get_vector(0)


def test_publication_typed_search_and_document_inspection(collection):
    receipt = collection.upsert(10, vector(), document(), operation_id='initial')
    assert not receipt.visible
    assert collection.count == 0
    assert ids(collection) == []
    assert collection.publish() == receipt.sequence
    assert collection.count == 1
    for mode in ('vector','text','hybrid'):
        assert ids(collection, mode=mode, where={
            'revision': {'eq':2**53+1}, 'published_at': {'lt':0},
            'price': {'gte':1.25,'lt':2}, 'category':'a', 'enabled':True}) == [10]
        assert ids(collection, mode=mode, where={'revision':{'lt':2**53+1}}) == []
        assert ids(collection, mode=mode, where={'published_at':{'gte':0}}) == []
        assert ids(collection, mode=mode, where={'category':{'exists':True}}) == [10]
    page = collection.documents(where={'revision': {'eq':2**53+1}})
    assert page == {'rows':[{'id':10, 'text':'sharedtoken', 'metadata':{
        'category':'a', 'revision':2**53+1, 'published_at':-1, 'price':1.25,
        'enabled':True}}], 'next_id':None}
    np.testing.assert_array_equal(collection.get_vector(10), vector())
    # Inspection must not advance publication or accepted state.
    before = collection.live.stats()
    collection.documents(); collection.get_vector(10); collection.stats()
    after = collection.live.stats()
    assert (before['accepted_seq'],before['visible_seq'],before['generation']) == (
        after['accepted_seq'],after['visible_seq'],after['generation'])


def test_replacement_deletion_idempotence_and_restart(tmp_path):
    root = tmp_path/'collection'
    with Collection.create(root,schema(),start_worker=False) as c:
        first = c.upsert(10,vector(),document(),operation_id='add')
        assert c.upsert(10,vector(),document(),operation_id='add') == first
        c.publish()
        updated = c.upsert(10,vector(sign=-1),document('replacementtoken','new'),
                           operation_id='replace',expected_revision=first.revision)
        assert ids(c,where={'category':'a'}) == [10]
        c.publish()
        assert ids(c,where={'category':'a'}) == []
        assert ids(c,where={'category':'new'}) == [10]
        assert c.search(mode='text',text='replacementtoken')[0] == [10]
        assert c.search(mode='text',text='sharedtoken')[0] == []
        assert c.search(vector(),where={'category':'new'})[1][0] < -.999
        with pytest.raises(LiveConflict):
            c.delete(10,operation_id='stale-delete',expected_revision=first.revision)
        pending = c.delete(10,operation_id='delete',expected_revision=updated.revision)
        assert c.count == 1
    with Collection(root,start_worker=False) as c:
        assert c.count == 1
        assert c.live.stats()['pending'] == 1
        assert c.publish() == pending.sequence
        assert c.count == 0
        assert c.documents()['rows'] == []
        for mode in ('vector','text','hybrid'):
            assert ids(c,mode=mode) == []
        with pytest.raises(KeyError):
            c.get_vector(10)
        # Replaying an old accepted request cannot resurrect the deleted version.
        replay = c.upsert(10,vector(),document(),operation_id='add')
        assert (replay.sequence,replay.revision,replay.operation_id) == (first.sequence,first.revision,first.operation_id)
        assert replay.visible
        assert c.count == 0
        c.upsert(10,vector(),document('resurrectedtoken'),operation_id='resurrect')
        c.publish()
        assert c.search(mode='text',text='resurrectedtoken')[0] == [10]


def test_document_pages_are_filtered_and_have_a_resume_cursor(collection):
    populate(collection)
    page = collection.documents(limit=1)
    assert [r['id'] for r in page['rows']] == [10]
    assert page['next_id'] == 20
    page2 = collection.documents(start_id=page['next_id'],limit=1)
    assert [r['id'] for r in page2['rows']] == [20]
    assert page2['next_id'] == 30
    page3 = collection.documents(start_id=page2['next_id'],limit=1)
    assert [r['id'] for r in page3['rows']] == [30]
    assert page3['next_id'] is None
    filtered = collection.documents(where={'category':'b'},limit=1)
    assert [r['id'] for r in filtered['rows']] == [30]
    assert filtered['next_id'] is None


def test_memory_counts_all_sessions_and_concurrent_results_match(collection):
    populate(collection)
    stats = collection.stats()
    native = stats['native_memory']
    assert native['sessions'] == 2
    assert native['private_bytes'] >= 16*1024**2
    assert stats['tracked_bytes'] == native['shared_bytes'] + native['sessions']*native['private_bytes']
    assert stats['text_cache_bytes'] == collection.text.cache_bytes
    assert stats['active_count'] == collection.count == 3
    assert stats['live']['query_sessions'] == 2
    expected = {mode: collection.search(vector() if mode != 'text' else None,
                'sharedtoken' if mode != 'vector' else None,mode=mode)[:2]
                for mode in ('vector','text','hybrid')}
    def search(i):
        mode = ('vector','text','hybrid')[i%3]
        actual = collection.search(vector() if mode != 'text' else None,
            'sharedtoken' if mode != 'vector' else None,mode=mode)[:2]
        return actual == expected[mode]
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert all(pool.map(search,range(24)))


def test_writer_ownership_and_reopen_query_session_choice(collection):
    populate(collection)
    with pytest.raises((OSError,RuntimeError)):
        Collection(collection.directory,start_worker=False)
    assert collection.count == 3
    root = collection.directory
    collection.close()
    collection.close()
    for call in (lambda: collection.count, collection.stats, collection.publish,
                 lambda: collection.search(vector()), collection.documents):
        with pytest.raises(RuntimeError,match='closed'):
            call()
    with Collection(root,start_worker=False,query_sessions=1) as c:
        assert c.count == 3
        assert c.stats()['native_memory']['sessions'] == 1


def test_bounded_live_capacity_never_silently_accepts_or_drops(tmp_path):
    with Collection.create(tmp_path/'collection',schema(),start_worker=False,
                           max_delta_vectors=2) as c:
        c.upsert(1,vector(),document(),operation_id='one')
        c.upsert(2,vector(),document(),operation_id='two')
        before = c.live.stats()
        with pytest.raises(LiveBackpressure):
            c.upsert(3,vector(),document(),operation_id='three')
        assert c.live.stats()['accepted_seq'] == before['accepted_seq']
        c.publish()
        assert c.count == 2
        with pytest.raises(LiveBackpressure):
            c.upsert(3,vector(),document(),operation_id='three')
        # Updating an existing delta row needs no extra slot; deletion frees one.
        c.upsert(1,vector(sign=-1),document(),operation_id='replace-one')
        c.delete(2,operation_id='delete-two')
        c.publish()
        c.upsert(3,vector(),document(),operation_id='three')
        c.publish()
        assert set(ids(c)) == {1,3}


def test_invalid_mapped_writes_and_queries_do_not_change_state(collection):
    bad_documents = [dict(document(),unknown=1), dict(document(),revision=True),
                     dict(document(),price=float('nan')), dict(document(),enabled='true'),
                     dict(document(),published_at='2026-01-01'), {'category':'a'}]
    before = collection.live.stats()['accepted_seq']
    for i, doc in enumerate(bad_documents):
        with pytest.raises((TypeError,ValueError)):
            collection.upsert(i,vector(),doc,operation_id=f'invalid-{i}')
    for v in (np.zeros(128), np.ones(127), np.full(128,float('inf'))):
        with pytest.raises((TypeError,ValueError)):
            collection.upsert(1,v,document(),operation_id='invalid-vector')
    assert collection.live.stats()['accepted_seq'] == before
    assert collection.count == 0
    for where in ({'unknown':1}, {'revision':{'gte':True}}, {'category':{'lt':'z'}}):
        with pytest.raises((TypeError,ValueError)):
            ids(collection,where=where)
    for query in (lambda: collection.search(vector(),text='text',mode='vector'),
                  lambda: collection.search(vector(),text='text',mode='text'),
                  lambda: collection.search(vector(),mode='script')):
        with pytest.raises(ValueError):
            query()


@pytest.mark.parametrize('dimension',[1,3,128,384,768,1024])
def test_public_collection_dimensions_and_saved_live_vector_width(tmp_path,dimension):
    with Collection.create(tmp_path/'collection',schema(dimension),start_worker=False) as c:
        q = vector(dimension)
        c.upsert(7,q,document(),operation_id='seven')
        c.publish()
        out, scores, _ = c.search(q,top_k=1)
        assert out == [7]
        assert scores[0] > .999
        assert c.get_vector(7).shape == (dimension,)
        with c.text._lease() as connection:
            row = connection.execute('SELECT length(vector) FROM live_vectors WHERE doc_id=7').fetchone()
        assert row == (dimension*2,)


def test_no_overwrite_or_unsupported_mapping_creation(tmp_path):
    root = tmp_path/'exists'
    root.mkdir()
    (root/'keep').write_text('unchanged')
    with pytest.raises(FileExistsError):
        Collection.create(root,schema(),start_worker=False)
    assert (root/'keep').read_text() == 'unchanged'
    assert sorted(p.name for p in root.iterdir()) == ['keep']
    with pytest.raises(ValueError):
        Collection.create(tmp_path/'unsupported',IndexMapping(128,'m',{
            'tags':{'type':'keyword','multi':True}}),start_worker=False)
    assert not (tmp_path/'unsupported').exists()


def test_json_and_dsl_queries_use_the_same_collection_contract(collection):
    populate(collection)
    q = compile_query('FROM "articles-*" SEARCH HYBRID(text=:q,vector=:v) '
        'WHERE category="a" AND revision > :minimum LIMIT 2',
        {'q':'sharedtoken','v':vector().tolist(),'minimum':2**53},mapping=collection.mapping)
    actual = collection.search(q.vector,q.text,mode=q.mode,where=q.where,top_k=q.top_k)
    expected = collection.search(vector(),'sharedtoken',mode='hybrid',
        where={'category':'a','revision':{'gt':2**53}},top_k=2)
    assert actual[:2] == expected[:2]
    assert set(actual[0]) == {10,20}
