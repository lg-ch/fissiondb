"""Administrative pages are seek-based and expose the current native tag state."""
import json
import threading
from urllib.error import HTTPError
from urllib.request import Request,urlopen
import numpy as np
import pytest
from fissiondb import AnchorIndex
from fissiondb.console import Catalog,ConsoleServer


def ingest(index,x,metadata):
    for first in range(0,len(x),128):index.insert_batch(x[first:first+128],metadata[first:first+128],group_commit=True)
    index.flush_fission()


def test_seek_paging_metadata_filters_and_mutations(tmp_path):
    n=730;x=np.random.default_rng(41).normal(size=(n,64)).astype('f4')
    meta=[{'topic':'science' if i%2 else 'history','age':i,'tags':['a','b'],'published':True,'empty':[]} for i in range(n)]
    meta[0]['text']='Échantillon = <script>safe display</script>'
    with AnchorIndex.create(tmp_path/'db',64,cell_capacity=128,auto_pack_bytes=0) as index:
        ingest(index,x,meta)
        all_ids=[];cursor=0
        while True:
            page=index.documents(start_id=cursor,limit=37)
            assert page['total']==n and not page['original_types_preserved']
            assert all(not any('.b3' in f for f in r['metadata']) for r in page['rows'])
            all_ids.extend(r['id'] for r in page['rows'])
            if not page['has_more']:break
            assert page['next_cursor']>cursor;cursor=page['next_cursor']
        assert all_ids==list(range(n))
        row=index.documents(limit=1)['rows'][0]
        assert row['metadata']['text']==meta[0]['text'] and row['metadata']['published']=='true'
        assert row['metadata']['age']=='0' and row['metadata']['tags']==['a','b'] and row['metadata']['empty']==[]
        page=index.documents(where={'topic':'science'},limit=200)
        assert page['total']==n//2 and [r['id'] for r in page['rows']]==list(range(1,400,2))
        page=index.documents(where={'age':('range',10,20)},limit=200)
        assert [r['id'] for r in page['rows']]==list(range(10,21))
        assert index.documents(where={'topic':('re','^s')},limit=200)['total']==n//2
        assert index.documents(where={'unknown':'value'})['rows']==[]
        assert index.documents(start_id=2**32)['rows']==[]
        index.set_metadata(17,{'topic':'changed'})
        index.add_metadata([17],{'extra':'new'})
        row=index.documents(start_id=17,limit=1)['rows'][0]
        assert row['metadata']=={'extra':'new','topic':'changed'}
        for i in range(100):index.delete(i)
        page=index.documents(limit=5)
        assert [r['id'] for r in page['rows']]==list(range(100,105)) and page['total']==n-100
        assert index.documents(where={'age':('range',0,50)})['total']==0
    with AnchorIndex(tmp_path/'db',tmp_path/'db/base.f16bin',residual_dir=tmp_path/'db/residual',live_dir=tmp_path/'db/live') as index:
        assert index.documents(limit=1)['rows'][0]['id']==100


def test_metadata_larger_than_initial_buffer_and_empty_index(tmp_path):
    x=np.random.default_rng(42).normal(size=(160,64)).astype('f4')
    with AnchorIndex.create(tmp_path/'db',64,auto_pack_bytes=0) as index:
        assert index.documents()['rows']==[]
        metadata=[{f'f{j}':'v'*240 for j in range(16)} for i in range(len(x))]
        ingest(index,x,metadata)
        page=index.documents(limit=100)
        assert len(page['rows'])==100 and all(len(row['metadata'])==16 for row in page['rows'])
        for params in ({'limit':0},{'limit':201},{'start_id':-1}):
            with pytest.raises(ValueError):index.documents(**params)


def test_document_http_api_and_detail(tmp_path):
    root=tmp_path/'collections';root.mkdir();x=np.random.default_rng(43).normal(size=(280,64)).astype('f4')
    with AnchorIndex.create(root/'db',64,auto_pack_bytes=0) as index:ingest(index,x,[{'category':'yes' if i%2 else 'no'} for i in range(len(x))])
    cat=Catalog([root],tmp_path/'catalog.json');entry=cat.register(root/'db')
    entry.index=AnchorIndex(root/'db',root/'db/base.f16bin',residual_dir=root/'db/residual',live_dir=root/'db/live');entry.state='loaded'
    server=ConsoleServer(('127.0.0.1',0),cat);thread=threading.Thread(target=server.serve_forever);thread.start()
    origin=f'http://127.0.0.1:{server.server_port}'
    def api(path,body=None):
        req=Request(origin+path,None if body is None else json.dumps(body).encode(),{'Content-Type':'application/json'})
        try:
            with urlopen(req) as response:return response.status,json.load(response)
        except HTTPError as exc:return exc.code,json.load(exc)
    try:
        endpoint=f'/api/indexes/{entry.id}/documents'
        status,page=api(endpoint,{'where':{'category':'yes'},'limit':25})
        assert status==200 and len(page['rows'])==25 and page['fields']==['category'] and page['total']==140
        status,row=api(endpoint+'/17');assert status==200 and row['metadata']=={'category':'yes'} and len(row['vector_preview'])==16
        assert api(endpoint+'/9999')[0]==404
        entry.index.delete(17);assert api(endpoint+'/17')[0]==404
        assert api(endpoint,{'limit':201})[0]==400
        assert api(endpoint,{'where':[]})[0]==400
        entry.index.close();entry.index=None;entry.state='unloaded'
        assert api(endpoint,{})[0]==400
        with urlopen(origin+'/documents.js') as response:assert response.status==200
    finally:server.shutdown();server.server_close();thread.join();cat.close()
