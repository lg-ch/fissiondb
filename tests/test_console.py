"""Console controls real indexes, keeps inventory cheap, and reports scoped RAM."""
import json
import threading
import time
from urllib.request import Request,urlopen
from urllib.error import HTTPError
import numpy as np
import pytest
from fissiondb import AnchorIndex
from fissiondb.console import Catalog,ConsoleServer,offline_snapshot,distribution,disk_usage


@pytest.fixture
def console(tmp_path):
    root=tmp_path/'collections';root.mkdir()
    cat=Catalog([root],tmp_path/'catalog.json')
    server=ConsoleServer(('127.0.0.1',0),cat)
    thread=threading.Thread(target=server.serve_forever);thread.start()
    url=f'http://127.0.0.1:{server.server_port}'
    def request(path,body=None,headers=None):
        h={'Content-Type':'application/json',**(headers or {})}
        req=Request(url+path,None if body is None else json.dumps(body).encode(),h)
        try:
            with urlopen(req,timeout=10) as r:return r.status,json.load(r)
        except HTTPError as e:return e.code,json.load(e)
    yield root,cat,request,url
    server.shutdown();server.server_close();thread.join();cat.close()


def wait(cat,job):
    for _ in range(250):
        state=cat.jobs[job['id']]
        if state['state'] in ('done','failed'):
            assert state['state']=='done',state
            return
        time.sleep(.02)
    raise AssertionError('Admin job timed out')


def test_create_insert_query_inspect_and_unload(console):
    root,cat,api,url=console
    code,result=api('/api/create',{'name':'test-index','dim':64})
    assert code==202;wait(cat,result['job']);key=result['id']
    x=np.random.default_rng(87).normal(size=(420,64)).astype('f4')
    for start in range(0,len(x),210):
        code,insert=api(f'/api/indexes/{key}/insert',{'vectors':x[start:start+210].tolist(),'metadata':[{'group':'yes'}]*len(x[start:start+210])})
        assert code==200
    code,flush=api(f'/api/indexes/{key}/flush',{});assert code==202;wait(cat,flush['job'])
    code,index=api(f'/api/indexes/{key}?limit=10&sort=id')
    assert code==200 and index['documents']==420 and index['dim']==64
    assert index['cells']>2 and index['distribution']['total']==index['cells']
    assert index['distribution']['entries']==840
    assert index['ram']['tracked_bytes']>0 and index['disk']['allocated_bytes']>0
    assert len(index['distribution']['rows'])==min(10,index['cells'])
    code,result=api(f'/api/indexes/{key}/search',{'doc_id':17,'nprobe':1024,'where':{'group':'yes'}})
    assert code==200 and result['hits'][0]['id']==17 and result['hits'][0]['score']==pytest.approx(1,abs=1e-6)
    code,result2=api(f'/api/indexes/{key}/search',{'vector':x[17].tolist(),'nprobe':1024})
    assert code==200 and result2['hits'][0]['id']==17
    assert result2['stats']['live']['direct_reads']==result2['stats']['live']['code_reads']>0
    assert api(f'/api/indexes/{key}/search',{'vector':[1,2]})[0]==400
    assert api(f'/api/indexes/{key}/search',{'doc_id':1000})[0]==400
    code,j=api(f'/api/indexes/{key}/unload',{});assert code==202;wait(cat,j['job'])
    code,index=api(f'/api/indexes/{key}');assert code==200
    assert index['state']=='unloaded' and index['ram']['tracked_bytes'] is None
    assert index['distribution']['entries']==840
    assert api(f'/api/indexes/{key}/search',{'doc_id':0})[0]==400
    assert api(f'/api/indexes/{key}/remove',{})[0]==200
    assert (root/'test-index/live/live.log').is_file()
    assert api('/api/indexes')[1]['indexes']==[]


def test_native_vector_and_cell_snapshot_handles_mutation(tmp_path):
    x=np.random.default_rng(88).normal(size=(400,768)).astype('f4')
    with AnchorIndex.create(tmp_path/'db',768,cell_capacity=64,auto_pack_bytes=0) as index:
        for first in range(0,len(x),100):index.insert_batch(x[first:first+100],group_commit=True)
        index.flush_fission();counts,slots=index.cell_allocations()
        assert counts.sum()==800 and np.all(slots>=counts)
        np.testing.assert_allclose(index.get_vector(17),x[17]/np.linalg.norm(x[17]),atol=1e-6)
        index.update(17,x[30]);np.testing.assert_allclose(index.get_vector(17),x[30]/np.linalg.norm(x[30]),atol=1e-6)
        index.delete(17)
        with pytest.raises(ValueError):index.get_vector(17)
        with pytest.raises(ValueError):index.get_vector(-1)
    snap=offline_snapshot(tmp_path/'db')
    assert snap['dim']==768 and snap['documents']==400


def test_catalog_security_persistence_and_static_assets(console,tmp_path):
    root,cat,api,url=console
    assert api('/api/indexes',headers={'Host':'untrusted.example'})[0]==403
    assert api('/api/register',{'path':str(tmp_path)})[0]==400
    assert api('/api/create',{'name':'../escape','dim':64})[0]==400
    assert api('/api/create',{'name':'too-wide','dim':2048})[0]==400
    assert api('/api/create',{'name':'cross-site','dim':64},headers={'Origin':'https://untrusted.example'})[0]==403
    for file in ('','app.js','style.css'):
        with urlopen(url+'/'+file) as response:assert response.status==200 and len(response.read())>100
    assert api('/../console.py')[0]==404
    code,r=api('/api/create',{'name':'persisted','dim':128});wait(cat,r['job'])
    assert api(f'/api/indexes/{r["id"]}/rename',{'name':'<script>display as text</script>'})[0]==200
    other=Catalog([root],cat.state_path)
    assert other.get(r['id']).name=='<script>display as text</script>';other.close()
    # A symlink must not allow registering a collection outside the allowed root.
    (root/'outside').symlink_to(tmp_path,target_is_directory=True)
    assert api('/api/register',{'path':str(root/'outside')})[0]==400


def test_load_job_leaves_inventory_responsive(console,monkeypatch):
    root,cat,api,url=console
    with AnchorIndex.create(root/'db',64,auto_pack_bytes=0):pass
    e=cat.register(root/'db')
    import fissiondb.anchors as anchors
    entered=threading.Event();release=threading.Event();native=anchors.AnchorIndex
    def opening(*args,**kwargs):
        entered.set();assert release.wait(5);return native(*args,**kwargs)
    monkeypatch.setattr(anchors,'AnchorIndex',opening)
    job=cat.job(e,'load');assert entered.wait(2)
    started=time.monotonic();code,result=api('/api/indexes')
    assert code==200 and time.monotonic()-started<1 and result['indexes'][0]['state']=='loading'
    assert api(f'/api/indexes/{e.id}/load',{})[0]==400
    release.set();wait(cat,job)


def test_distribution_and_file_accounting(tmp_path):
    (tmp_path/'data').write_bytes(b'x'*100)
    (tmp_path/'link').symlink_to(tmp_path/'data')
    assert disk_usage(tmp_path)['logical_bytes']==100
    d=distribution(np.array([0,100,40],dtype='u4'),np.array([0,512,512],dtype='u4'),128,limit=1)
    assert d['rows'][0]['id']==1 and d['entries']==140 and sum(b['count'] for b in d['bins'])==3
    legacy=distribution(np.array([100]),None)
    assert legacy['rows'][0]['slots'] is None and legacy['reserved_bytes'] is None


def test_network_bind_and_api_key(console):
    root,cat,api,url=console
    with pytest.raises(ValueError,match='FISSIONDB_API_KEY'):ConsoleServer(('0.0.0.0',0),cat)
    # Public shell contains no index data; API endpoints require the configured key.
    other=ConsoleServer(('127.0.0.1',0),cat,api_key='test-only-key')
    thread=threading.Thread(target=other.serve_forever);thread.start()
    target=f'http://127.0.0.1:{other.server_port}/api/indexes'
    try:
        with pytest.raises(HTTPError) as failure:urlopen(target)
        assert failure.value.code==401
        with urlopen(Request(target,headers={'X-API-Key':'test-only-key'})) as response:assert response.status==200
    finally:other.shutdown();other.server_close();thread.join()


def test_mapped_collection_http_creation_search_mutations_and_delete(console):
    root,cat,api,url=console
    mapping={'version':1,'vector':{'dimensions':64,'model':'console-mapped-test','metric':'cosine'},
             'fields':{'body':'text','category':'keyword','revision':'int64','published_at':'timestamp'}}
    code,created=api('/api/create',{'name':'mapped-2026','mapping':mapping})
    assert code==202;wait(cat,created['job']);key=created['id']
    code,desc=api(f'/api/indexes/{key}')
    assert code==200 and desc['engine']=='collection' and desc['documents']==0
    assert desc['mapping']['vector']['dimensions']==64 and desc['ram']['tracked_bytes']>0
    vec=[1.0]+[0.0]*63
    payload={'doc_id':7,'vector':vec,'document':{'body':'testtoken retrieval','category':'news',
        'revision':2**53+1,'published_at':'2026-01-01T00:00:00Z'},'operation_id':'console-add'}
    code,receipt=api(f'/api/indexes/{key}/upsert',payload)
    assert code==200 and not receipt['visible']
    code,job=api(f'/api/indexes/{key}/flush',{});assert code==202;wait(cat,job['job'])
    assert api(f'/api/indexes/{key}/upsert',payload)[1]['sequence']==receipt['sequence']
    for mode in ('vector','text','hybrid'):
        query={'pattern':'mapped-*','mode':mode,'where':{'revision':{'eq':2**53+1}}}
        if mode!='text':query['vector']=vec
        if mode!='vector':query['text']='testtoken'
        status,result=api('/api/search',query)
        assert status==200,result
        assert result['hits'][0]['id']==7 and result['hits'][0]['index_id']==key
    status,result=api('/api/query',{'query':'FROM "mapped-*" SEARCH HYBRID(text=:q,vector=:v) WHERE revision > 9007199254740992 LIMIT 10',
                                  'parameters':{'q':'testtoken','v':vec}})
    assert status==200 and result['hits'][0]['id']==7
    status,raw_receipt=api(f'/api/indexes/{key}/upsert',{'doc_id':8,'vector':vec,'operation_id':'exact-browser-int',
        'document_json':'{"body":"exacttoken","category":"news","revision":9223372036854775807,"published_at":"2026-01-01T00:00:00Z"}'})
    assert status==200,raw_receipt
    wait(cat,api(f'/api/indexes/{key}/flush',{})[1]['job'])
    status,exact=api('/api/query',{'query':'FROM "mapped-*" SEARCH TEXT(text=:q) WHERE revision=:r',
        'parameters_json':'{"q":"exacttoken","r":9223372036854775807}'})
    assert status==200 and [h['id'] for h in exact['hits']]==[8]
    assert api(f'/api/indexes/{key}/documents/8')[1]['metadata']['revision']==2**63-1
    assert api('/api/query',{'query':'FROM "mapped-*" SEARCH TEXT(text=:q)',
        'parameters_json':'{"q":"first","q":"second"}'})[0]==400
    status,page=api(f'/api/indexes/{key}/documents',{'limit':25})
    assert status==200 and page['rows'][0]['metadata']['revision']==2**53+1 and page['typed_metadata'] and not page['original_types_preserved']
    status,row=api(f'/api/indexes/{key}/documents/7')
    assert status==200 and row['text']=='testtoken retrieval' and row['typed_metadata'] and not row['original_types_preserved']
    assert api(f'/api/indexes/{key}/search',{'mode':'text','text':'testtoken'})[1]['hits'][0]['id']==7
    assert api(f'/api/indexes/{key}/search',{'vector':vec,'nprobe':1024})[0]==400
    assert api(f'/api/indexes/{key}/delete',{'doc_id':7,'operation_id':'console-delete'})[0]==200
    wait(cat,api(f'/api/indexes/{key}/flush',{})[1]['job'])
    assert api(f'/api/indexes/{key}/documents/7')[0]==404
    wait(cat,api(f'/api/indexes/{key}/unload',{})[1]['job'])
    assert api(f'/api/indexes/{key}')[1]['source']=='collection_manifest'
    status,preview=api('/api/indexes/delete-preview',{'pattern':'mapped-*'})
    assert status==200
    status,deleted=api('/api/indexes/delete-confirm',{'token':preview['token'],'confirmation':'DELETE'})
    assert status==200,deleted
    assert deleted['deleted']==[key] and not (root/'mapped-2026').exists()


def test_mapped_pattern_uses_global_bm25_and_namespaced_hybrid(console):
    root,cat,api,url=console
    mapping={'version':1,'vector':{'dimensions':64,'model':'pattern-model','metric':'cosine'},
             'fields':{'body':'text','category':'keyword','revision':'int64'}}
    vec=[1.0]+[0.0]*63
    keys=[]
    for name,body in [('news-2025','shared rare rare'),('news-2026','shared')]:
        status,created=api('/api/create',{'name':name,'mapping':mapping})
        assert status==202;wait(cat,created['job']);keys.append(created['id'])
        status,result=api(f'/api/indexes/{created["id"]}/upsert',{
            'doc_id':7,'vector':vec,'document':{'body':body,'category':'news','revision':2**63-1},
            'operation_id':'create-'+name})
        assert status==200,result
        wait(cat,api(f'/api/indexes/{created["id"]}/flush',{})[1]['job'])
    for mode,search in [('vector','VECTOR(vector=:v)'),('text','TEXT(text=:q)'),
                        ('hybrid','HYBRID(text=:q,vector=:v)')]:
        parameters={'r':2**63-1}
        if mode!='text':parameters['v']=vec
        if mode!='vector':parameters['q']='rare shared'
        status,result=api('/api/query',{
            'query':f'FROM "news-*" SEARCH {search} WHERE revision = :r LIMIT 10',
            'parameters_json':json.dumps(parameters)})
        assert status==200,result
        assert result['mode']==mode
        assert {(hit['index'],hit['index_id'],hit['id']) for hit in result['hits']}=={
            ('news-2025',keys[0],7),('news-2026',keys[1],7)}
        assert result['stats']['indexes']==2
        if mode!='vector':
            assert result['stats']['global_bm25']=={
                'documents':2,'tokens':4,'dfs':{'rare':1,'shared':2}}
    assert api(f'/api/indexes/{keys[1]}/rename',{'name':'news-2025'})[0]==200
    status,result=api('/api/search',{'pattern':'news-*','mode':'text','text':'shared'})
    assert status==400 and 'duplicate names' in result['error']
