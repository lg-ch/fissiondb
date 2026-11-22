"""Disk lexical retrieval: independent score oracle, durability and bounded joins."""
import concurrent.futures
import datetime
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading

import pytest
from fissiondb import TextIndex, TextBatchError, TextFilterTooBroad, reciprocal_rank_fusion
from fissiondb.metatypes import FloatSpec


def open_text(path, **kwargs):
    return TextIndex(path, cache_bytes=2*1024**2, readers=2, **kwargs)


def oracle(documents, query):
    words = [body.split() for body in documents]
    avg = sum(map(len, words)) / len(words)
    result = {}
    for term in set(query.split()):
        df = sum(term in row for row in words)
        idf = max(1e-6, math.log((len(words)-df+.5)/(df+.5)))
        for i, row in enumerate(words):
            tf = row.count(term)
            if tf:
                result[i] = result.get(i, 0) + idf * tf * 2.2 / (tf+1.2*(.25+.75*len(row)/avg))
    return sorted(result, key=lambda i: (-result[i], i)), result


def test_bm25_against_independent_oracle(tmp_path):
    docs = ['rare rare common', 'rare common common common', 'common other',
            'common', 'other other', 'different', 'else', 'last']
    with open_text(tmp_path/'text.db') as t:
        t.upsert_batch((i, body, {'lang': 'fr' if i % 2 else 'en'}) for i, body in enumerate(docs))
        for query in ('rare', 'common', 'rare common', 'absent'):
            ids, scores, _ = t.search(query, top_k=8)
            expected, values = oracle(docs, query)
            assert ids == expected
            assert scores == pytest.approx([values[i] for i in ids], rel=1e-10)
        ids, scores, _ = t.search('rare', top_k=1, where={'lang': 'fr'})
        assert ids == [1]  # Must filter before taking top-1.
        assert scores[0] == pytest.approx(oracle(docs, 'rare')[1][1])


def test_boolean_ranges_dates_multivalue_and_empty_filter(tmp_path):
    with open_text(tmp_path/'text.db', float_specs={'price': FloatSpec(2)}) as t:
        for i in range(12):
            t.upsert(i, 'cafe moteurs', {'year': 2000+i, 'active': i%2==0,
                     'tags': ['shared', str(i)], 'price': float(i),
                     'date': datetime.date(2020, 1, i+1)})
        assert t.search('café', top_k=12, where={'year': ('range', 2004, 2007)})[0] == [4,5,6,7]
        assert t.search('café', top_k=12, where={'year': ('range', 2007, 2004), 'active': True})[0] == [4,6]
        assert t.search('moteurs', where={'tags':['5','8']})[0] == [5,8]
        assert t.search('cafe', where={'price': ('range', 3.0, 5.0)})[0] == [3,4,5]
        assert t.search('cafe', where={'date': ('range', datetime.date(2020,1,3), datetime.date(2020,1,4))})[0] == [2,3]
        assert t.search('cafe', where={'missing': ('exists',)})[0] == []
        assert t.search('cafe', where={'tags': []})[0] == []
        assert t.search('!!!')[0] == []
        with pytest.raises(ValueError, match='regex'):
            t.search('cafe', where={'tags': ('re','.*')})
    with open_text(tmp_path/'text.db') as t:
        assert t.search('cafe', where={'price':3.0})[0] == [3]
    with pytest.raises(ValueError, match='FloatSpec'):
        open_text(tmp_path/'text.db', float_specs={'price':FloatSpec(3)})


def test_literal_query_not_fts_language(tmp_path):
    with open_text(tmp_path/'text.db') as t:
        t.upsert_batch([(0,'alpha beta',{}),(1,'alpha',{}),(2,'beta',{}),(3,'or',{})])
        assert set(t.search('alpha beta', mode='all')[0]) == {0}
        assert set(t.search('alpha beta', mode='any')[0]) == {0,1,2}
        assert set(t.search('"alpha" OR "beta"')[0]) == {0,1,2,3}
        with pytest.raises(ValueError):
            t.search('a\x00b')


def test_atomic_update_delete_reopen(tmp_path):
    path=tmp_path/'text.db'
    with open_text(path) as t:
        t.upsert(0,'before',{'status':'old'})
        t.upsert(0,'after',{'status':'new'})
        assert t.search('before')[0] == []
        assert t.search('after',where={'status':'old'})[0] == []
        assert t.search('after',where={'status':'new'})[0] == [0]
        assert t.delete(0) and not t.delete(0)
        t.upsert(5,'kept',{})
    with open_text(path) as t:
        assert t.search('after')[0] == []
        assert t.search('kept')[0] == [5]
        assert t.stats()['documents'] == 1
        with t._lease() as c:
            assert c.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'


def test_generator_failure_only_commits_complete_batches(tmp_path):
    def rows():
        for i in range(260):
            yield i, 'durable word', {}
        raise RuntimeError('upstream read failure')
    with open_text(tmp_path/'text.db') as t:
        with pytest.raises(TextBatchError) as exc:
            t.upsert_batch(rows())
        assert exc.value.committed == 256
        assert t.stats()['documents'] == 256
        assert len(t.search('durable',top_k=300)[0]) == 256
        assert t.upsert(999,'still usable') == 1


def test_crash_reopens_acknowledged_data(tmp_path):
    path=tmp_path/'text.db'
    code = "from fissiondb import TextIndex; import os,sys; t=TextIndex(sys.argv[1]); t.upsert(42,'committed',{'lang':'fr'}); os._exit(0)"
    subprocess.run([sys.executable,'-c',code,str(path)],check=True)
    with open_text(path) as t:
        assert t.search('committed',where={'lang':'fr'})[0] == [42]


def test_existing_unrelated_database_refused(tmp_path):
    path=tmp_path/'other.db'
    with sqlite3.connect(path) as c:
        c.execute('create table unrelated (id integer)')
    with pytest.raises(ValueError,match='unrelated'):
        open_text(path)
    with sqlite3.connect(path) as c:
        assert c.execute("select name from sqlite_master where type='table'").fetchall() == [('unrelated',)]


def test_cache_budget_pool_and_parallel_atomic_visibility(tmp_path):
    with open_text(tmp_path/'text.db') as t:
        t.upsert(0,'alpha',{'state':'a'})
        barrier=threading.Barrier(5)
        def reader():
            barrier.wait()
            for _ in range(40):
                assert t.search('alpha',where={'state':'b'})[0] == []
                assert t.search('beta',where={'state':'a'})[0] == []
        def writer():
            barrier.wait()
            for i in range(40):
                t.upsert(0,'beta' if i%2 else 'alpha',{'state':'b' if i%2 else 'a'})
        with concurrent.futures.ThreadPoolExecutor(5) as pool:
            futures=[pool.submit(reader) for _ in range(4)]+[pool.submit(writer)]
            for f in futures:
                f.result(timeout=30)
        assert len(t._connections) == 3
        assert sum(-c.execute('PRAGMA cache_size').fetchone()[0]*1024 for c in t._connections) == t.cache_bytes
        assert all(c.execute('PRAGMA mmap_size').fetchone()[0] == 0 for c in t._connections)
        assert all(c.execute('PRAGMA temp_store').fetchone()[0] == 1 for c in t._connections)
    with pytest.raises(RuntimeError,match='closed'):
        t.search('alpha')


def test_rrf_duplicates_and_deterministic_ties():
    ids,scores=reciprocal_rank_fusion(([4,2],[2,4],[9,9]),top_k=3)
    assert ids == [2,4,9]
    assert scores == pytest.approx([1/61+1/62,1/61+1/62,1/61])


def test_hybrid_native_and_selective_join(tmp_path):
    import numpy as np
    from fissiondb import AnchorIndex
    vectors=np.zeros((180,64),dtype=np.float32)
    vectors[:,0]=1
    vectors[0,0]=0; vectors[0,1]=1  # lexical best is absent from vector top-5
    root=tmp_path/'vectors'
    with AnchorIndex.create(root,64,cell_capacity=64,auto_pack_bytes=0) as index, open_text(tmp_path/'text.db') as text:
        metadata=[{'language':'fr' if i<170 else 'en','year':2000+i} for i in range(180)]
        index.insert_batch(vectors,metadata,group_commit=True)
        index.flush_fission()
        text.upsert_batch((i,'needle' if i in (0,175) else 'common',metadata[i]) for i in range(180))
        with index.context(nprobe=1536,rerank=400) as q:
            vector_ids,_,_=q.search(vectors[1],top_k=5,where={'language':'fr'})
            assert 0 not in vector_ids
            ids,_,stats=text.hybrid_search(q,vectors[1],'needle',top_k=5,rank_window=5,where={'language':'fr'})
            assert 0 in ids and 175 not in ids
            assert stats['lexical_candidates']==1 and stats['vector_candidates']==5
            found,_,_=text.search_filtered_vectors(q,vectors[1],'needle',where={'language':'fr'})
            assert list(found)==[0]
            found,_,_=text.search_filtered_vectors(q,vectors[1],'absent')
            assert len(found)==0
            with pytest.raises(TextFilterTooBroad):
                text.search_filtered_vectors(q,vectors[1],'common',max_filter_ids=10)
            with pytest.raises(ValueError):
                text.hybrid_search(q,vectors[1],'needle',rank_window=401)
            # Explicitly synchronize both stores: the bridge does not hide this obligation.
            index.delete(0);text.delete(0)
            assert text.hybrid_search(q,vectors[1],'needle',where={'language':'fr'})[2]['lexical_candidates']==0
        assert index.fission_stats['center_dim']==64


@pytest.mark.parametrize('value',[-1,2**32-1,True])
def test_invalid_id_does_not_mutate(tmp_path,value):
    with open_text(tmp_path/'text.db') as t:
        with pytest.raises(TextBatchError):
            t.upsert(value,'text')
        assert t.stats()['documents']==0


def test_rrf_rejects_unbounded_input():
    with pytest.raises(ValueError,match='10000'):
        reciprocal_rank_fusion((range(10001),))
    with pytest.raises(ValueError,match='16 rankings'):
        reciprocal_rank_fusion(([1] for _ in range(17)))


def test_oversized_document_and_metadata_rejected(tmp_path):
    with open_text(tmp_path/'text.db',batch_bytes=4096,max_document_bytes=1024) as t:
        for body,meta in [('a'*1025,{}),('small',{'tag':'x'*300})]:
            with pytest.raises(TextBatchError):
                t.upsert(0,body,meta)
        assert t.stats()['documents']==0
