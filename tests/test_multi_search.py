"""Global lexical statistics and one RRF over namespaced index results."""
from concurrent.futures import ThreadPoolExecutor
import numpy as np
import pytest

from fissiondb import Collection, IndexMapping, TextIndex, SearchQuery, search_collections
from fissiondb.native import text_library


@pytest.fixture
def corpus(tmp_path):
    schema = IndexMapping(64, 'multi-model', {'body':'text', 'tag':'keyword', 'number':'int64'})
    indexes = {name:Collection.create(tmp_path/name, schema, start_worker=False, query_sessions=2)
               for name in ('left','right')}
    union = TextIndex(tmp_path/'union.db', native_library=text_library(), ordered_fields={'number':'int64'})
    records = []
    for part,(name,index) in enumerate(indexes.items()):
        for doc in range(12):
            body = ('rare '*(doc%3+1) if doc<(1 if part==0 else 8) else '') + 'common '*(1+doc%5) + ('extra '*20 if part else '')
            vector = np.zeros(64,'f4'); vector[doc%4]=1
            metadata = {'tag':'a' if doc%2 else 'b', 'number':part*100+doc}
            index.upsert(doc,vector,dict(body=body,**metadata),operation_id=f'initial-{doc}')
            records.append((part*1000+doc,body,metadata))
        index.publish()
    union.upsert_batch(records); union.rebuild_block_max()
    try: yield indexes, union
    finally:
        for index in indexes.values(): index.close()
        union.close()


def query(mode='hybrid',where=None,top_k=10):
    vector = [1.0]+[0.0]*63
    raw = {'index_pattern':'*','mode':mode,'top_k':top_k,'where':where or {}}
    if mode!='text': raw['vector']=vector
    if mode!='vector': raw['text']='rare common'
    return SearchQuery.from_dict(raw)


def key_from_union(doc):
    return ('left' if doc<1000 else 'right',doc%1000)


@pytest.mark.parametrize('where',[None,{'tag':'a'},{'number':{'gte':4,'lt':108}}])
def test_global_bm25_matches_one_union_index_before_pruning(corpus,where):
    indexes,union=corpus
    result=search_collections(indexes,query('text',where),lexical_window=20)
    expected_ids,expected_scores,_=union.search('rare common',top_k=10,where=where,backend='block-max-wand-native')
    assert [(hit['index'],hit['id']) for hit in result['hits']]==[key_from_union(i) for i in expected_ids]
    np.testing.assert_array_equal([hit['score'] for hit in result['hits']],expected_scores)
    assert result['stats']['global_bm25']['documents']==24


def test_hybrid_reduces_global_branches_before_one_rrf(corpus):
    indexes,union=corpus
    lexical=union.search('rare common',top_k=20,backend='block-max-wand-native')[0]
    dense=[]
    for name,index in indexes.items():
        ids,scores,_=index.search(query('vector').vector,top_k=20)
        dense.extend((float(score),name,doc) for doc,score in zip(ids,scores))
    dense.sort(key=lambda item:(-item[0],item[1],item[2]))
    totals={}
    for ranking in ([key_from_union(i) for i in lexical],[(n,d) for _,n,d in dense[:20]]):
        for rank,key in enumerate(ranking,1): totals[key]=totals.get(key,0)+1/(60+rank)
    expected=sorted(totals,key=lambda key:(-totals[key],key))[:10]
    result=search_collections(indexes,query(),rank_window=20,lexical_window=20)
    assert [(hit['index'],hit['id']) for hit in result['hits']]==expected
    np.testing.assert_array_equal([h['score'] for h in result['hits']],[totals[k] for k in expected])


def test_namespaces_and_concurrent_requests_do_not_duplicate_or_deadlock(corpus):
    indexes,_=corpus
    reference=search_collections(indexes,query('vector'))['hits']
    assert len({(h['index'],h['id']) for h in reference})==len(reference)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(lambda _:search_collections(dict(reversed(list(indexes.items()))),query('vector')),range(4)))
    assert all(row['hits']==reference for row in results)


def test_publication_between_shard_searches_keeps_pinned_statistics(corpus,monkeypatch):
    from fissiondb import _text_bmw_native as native
    indexes,_=corpus
    reference=search_collections(indexes,query())
    original=native.search
    fired=False
    def during(*args,**kwargs):
        nonlocal fired
        if not fired:
            fired=True
            indexes['right'].upsert(100,query('vector').vector,{'body':'rare rare','tag':'a','number':1000},operation_id='during')
            indexes['right'].publish()
        return original(*args,**kwargs)
    monkeypatch.setattr(native,'search',during)
    current=search_collections(indexes,query())
    assert current['hits']==reference['hits']
    assert current['stats']['global_bm25']['documents']==24
    after=search_collections(indexes,query())
    assert after['stats']['global_bm25']['documents']==25


def test_invalid_patterns_duplicate_handles_and_incompatible_models(corpus,tmp_path):
    indexes,_=corpus
    with pytest.raises(ValueError,match='same collection'):
        search_collections({'a':indexes['left'],'b':indexes['left']},query())
    with pytest.raises(ValueError,match='resolve'):
        search_collections(indexes,SearchQuery.from_dict({'index_pattern':'missing-*','mode':'text','text':'rare'}))
    with Collection.create(tmp_path/'other',IndexMapping(64,'other-model',{'body':'text'}),start_worker=False) as other:
        with pytest.raises(ValueError): search_collections({'a':indexes['left'],'b':other},query('vector'))
