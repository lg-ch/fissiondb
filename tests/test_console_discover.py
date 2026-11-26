import json
import threading

import numpy as np
import pytest

from fissiondb import AnchorIndex, Collection, IndexMapping
from fissiondb.console import Catalog
from fissiondb.query import compile_query
from test_console import console


def mapped(cat,name,*,field_type='int64',loaded=True):
    schema = IndexMapping(64,'discover-test',{'body':'text','category':'keyword',
                                          'n':field_type,'date':'timestamp'})
    index = Collection.create(cat.roots[0]/name,schema,start_worker=False)
    q = np.zeros(64,'f4');q[0]=1
    for doc in range(5):
        index.upsert(doc,q,dict(body='document '+str(doc),category='news' if doc%2 else 'sport',
            n=2**53+doc if field_type=='int64' else str(doc),date=2**53+doc),operation_id=str(doc))
    index.publish()
    entry = cat.register(index.directory,name)
    if loaded: entry.index=index;entry.state='loaded'
    else: index.close()
    return entry


def test_mapping_endpoint_reads_unloaded_schema_without_open_or_disk_walk(console,monkeypatch):
    _,cat,api,_=console
    a=mapped(cat,'news · A',loaded=False);b=mapped(cat,'news-b',field_type='keyword',loaded=False)
    monkeypatch.setattr(cat,'describe',lambda *a,**k:pytest.fail('No disk inventory scan'))
    code,result=api('/api/mappings?pattern=news*')
    assert code==200 and [x['name'] for x in result['indexes']]==['news · A','news-b']
    assert all(row['state']=='unloaded' and row['engine']=='collection' for row in result['indexes'])
    assert all(row['mapping']['vector']['dimensions']==64 and row['encoding_verified'] for row in result['indexes'])
    fields={row['name']:row for row in result['fields']}
    assert fields['category']['compatible'] and not fields['n']['compatible']
    assert fields['n']['types']==['int64','keyword']
    assert a.index is None and b.index is None


def test_discover_exact_chip_dsl_and_signed_seek_pages(console):
    _,cat,api,_=console
    a=mapped(cat,'news-a');b=mapped(cat,'news-b')
    body=dict(index_pattern='news-*',filter='WHERE category=:c AND date>=:lo',
        parameters_json=json.dumps({'c':'news','lo':2**53+1}),
        filters=[{'field':'n','op':'lte','value_json':str(2**53+3)}],limit=1)
    rows=[];cursor=None
    for _ in range(5):
        code,result=api('/api/documents/query',dict(body,cursor=cursor))
        assert code==200,result
        rows.extend(result['rows']);cursor=result['next_cursor']
        assert result['scope']['counts_computed'] is False
        if cursor is None:break
    assert [(row['index'],row['id']) for row in rows]==[('news-a',1),('news-a',3),('news-b',1),('news-b',3)]
    assert rows[0]['metadata']['n']==2**53+1
    assert rows[0]['typed_metadata']['n']['value_json']=='9007199254740993'
    assert rows[0]['filter_values']['date']=='9007199254740993'
    assert rows[0]['typed_metadata']['date']['type']=='timestamp'
    handed_off=compile_query('FROM "news-*" SEARCH TEXT(text="document") WHERE '+result['canonical_filter'],mapping=a.index.mapping)
    assert handed_off.where['date']=={'gte':2**53+1}
    code,detail=api(f'/api/indexes/{a.id}/documents/1')
    assert code==200 and detail['filter_values']==rows[0]['filter_values']
    assert detail['typed_metadata']==rows[0]['typed_metadata']
    assert detail['index_id']==a.id and detail['dimension']==64
    code,first=api('/api/documents/query',body);assert code==200
    token=first['next_cursor'];assert token
    for changed in (dict(body,cursor=token+'x'),dict(body,cursor=token,index_pattern='news-a'),
                    dict(body,cursor=token,filter='category="sport"',parameters_json='{}')):
        assert api('/api/documents/query',changed)[0]==400
    b.name='renamed'
    assert api('/api/documents/query',dict(body,cursor=token))[0]==400


def test_discover_empty_first_index_continues_and_contradictions_are_empty(console):
    _,cat,api,_=console
    mapped(cat,'a');mapped(cat,'b')
    cat.entries[next(key for key,e in cat.entries.items() if e.name=='a')].index.upsert(
        10,[1.0]+[0.0]*63,{'body':'unique','category':'only-a','n':1,'date':1},operation_id='unique')
    # Neither published nor a false total: no matching row in either base page.
    code,result=api('/api/documents/query',dict(filter='category="news"',
        filters=[{'field':'category','op':'eq','value_json':'"sport"'}]))
    assert code==200 and result['rows']==[] and result['next_cursor'] is None
    b=next(e for e in cat.entries.values() if e.name=='b')
    b.index.upsert(20,[1.0]+[0.0]*63,{'body':'unique','category':'only-b','n':20,'date':20},operation_id='unique')
    b.index.publish()
    code,result=api('/api/documents/query',dict(filter='category="only-b"',limit=1))
    assert code==200 and [(r['index'],r['id']) for r in result['rows']]==[('b',20)]
    code,result=api('/api/documents/query',dict(filter='n=9007199254740993',
        filters=[{'field':'n','op':'eq','value_json':'9007199254740994'}]))
    assert code==200 and result['rows']==[]


@pytest.mark.parametrize('patch',[
    {'limit':0},{'limit':201},{'limit':True},{'filter':'n>0 OR n<0'},
    {'filter':'body="document"'}, {'filter':'unknown=1'}, {'filter':'date="2026-01-01"'},
    {'parameters_json':'{"x":1,"x":2}'},{'filters':[{'field':'n','op':'eq','value_json':'9007199254740993.0'}]},
    {'filters':[{'field':'category','op':'ne','value_json':'"news"'}]},
    {'filters':[{'field':'n','op':'eq','value':1}]},{'cursor':1},{'offset':1},
])
def test_discover_invalid_inputs_fail_before_rows(console,patch):
    _,cat,api,_=console;mapped(cat,'one')
    code,result=api('/api/documents/query',patch)
    assert code==400,result


def test_discover_loaded_and_schema_checks_admission_and_work_limit(console,monkeypatch):
    _,cat,api,_=console
    a=mapped(cat,'a');b=mapped(cat,'b',field_type='keyword')
    assert api('/api/documents/query',{'filter':'n=1'})[0]==400
    b.state='unloaded'
    assert api('/api/documents/query',{})[0]==400
    b.state='loaded'
    with a.guard:
        # The HTTP worker cannot wait behind arbitrarily long maintenance.
        assert api('/api/documents/query',{'index_pattern':'a'})[0]==503
    cat.search_slots=threading.BoundedSemaphore(1);cat.search_slots.acquire()
    try:assert api('/api/documents/query',{'index_pattern':'a'})[0]==503
    finally:cat.search_slots.release()
    import fissiondb.console_discover as discover
    with monkeypatch.context() as patch:
        patch.setattr(discover,'MAX_STEPS',0)
        patch.setattr(discover,'MAX_SECONDS',-1)
        # Force the progress handler to run even on a tiny document fixture.
        a.index.text._writer.execute('CREATE TABLE budget_test(n)')
        a.index.text._writer.executemany('INSERT INTO budget_test VALUES (?)',[(i,) for i in range(2000)])
        patch.setattr(a.index.text,'_where',lambda where:(' AND EXISTS(SELECT 1 FROM budget_test WHERE n<0)',[]))
        code,result=api('/api/documents/query',{'index_pattern':'a'})
        assert code==503 and 'budget' in result['error']
    assert api('/api/documents/query',{'index_pattern':'a'})[0]==200  # handler removed, pool healthy


def test_discover_byte_budget_resumes_trimmed_rows_and_caps_text(console,monkeypatch):
    _,cat,api,_=console
    entry=mapped(cat,'one')
    entry.index.upsert(10,[1.0]+[0.0]*63,dict(body='é'*20000,category='news',n=10,date=10),operation_id='long')
    entry.index.publish()
    code,reference=api('/api/documents/query',{'limit':10})
    assert code==200 and reference['rows'][-1]['text_truncated']
    assert len(reference['rows'][-1]['text'])==16384
    import fissiondb.console_discover as discover
    with monkeypatch.context() as patch:
        # Fits several ordinary rows, but not the long text preview. The long
        # row stays at the next seek position rather than silently disappearing.
        patch.setattr(discover,'MAX_RESPONSE_BYTES',5000)
        code,page=api('/api/documents/query',{'limit':10})
        assert code==200 and page['next_cursor']
        assert len(json.dumps(page).encode())<=5000
        prefix=page['rows'];token=page['next_cursor']
    code,next_page=api('/api/documents/query',{'limit':10,'cursor':token})
    assert code==200
    assert [(r['index'],r['id']) for r in prefix+next_page['rows']]==[(r['index'],r['id']) for r in reference['rows']]


def test_legacy_single_index_is_readable_without_guessing_types(console):
    root,cat,api,_=console
    index=AnchorIndex.create(root/'legacy',64,auto_pack_bytes=0)
    q=np.zeros((3,64),'f4');q[:,0]=1
    index.insert_batch(q,[{'category':'news','n':'9007199254740993'},
                          {'category':'sport'},{'category':'news'}],group_commit=True)
    entry=cat.register(root/'legacy');entry.index=index;entry.state='loaded'
    code,schema=api('/api/mappings?pattern=legacy')
    assert code==200 and schema['indexes'][0]['mapping'] is None and schema['indexes'][0]['dimensions']==64
    assert schema['indexes'][0]['model'] is None and schema['fields']==[]
    code,result=api('/api/documents/query',{'index_pattern':'legacy','filter':'category="news"','limit':1})
    assert code==200 and result['rows'][0]['typed_metadata'] is False and result['next_cursor']
    assert result['rows'][0]['filter_values']['n']=='"9007199254740993"'
    code,next_page=api('/api/documents/query',{'index_pattern':'legacy','filter':'category="news"',
                                            'limit':1,'cursor':result['next_cursor']})
    assert code==200 and [r['id'] for r in next_page['rows']]==[2]
    assert api('/api/documents/query',{'index_pattern':'legacy','filter':'n>=1'})[0]==400
    assert api('/api/documents/query',{'index_pattern':'legacy','filter':'n=9007199254740993'})[0]==400
    mapped(cat,'typed')
    assert api('/api/documents/query',{})[0]==400
