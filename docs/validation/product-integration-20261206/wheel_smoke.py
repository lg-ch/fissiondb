"""Run from /tmp with PYTHONPATH pointing only at the installed local wheel."""
import json
from pathlib import Path
import sys
import tempfile
from contextlib import ExitStack
import importlib.resources
import numpy as np
from fissiondb import AnchorIndex, AnchorSearchGroup, IndexMapping
from fissiondb.anchors import _lib

installed=Path(sys.argv[1]).resolve();output=Path(sys.argv[2]).resolve()
assert Path(_lib._name).is_relative_to(installed),_lib._name
assert hasattr(_lib,'anchor_query_snapshot')
assert not hasattr(_lib,'anchor_query_route_frozen')
web=importlib.resources.files('fissiondb')/'web'
assets=sorted(p.name for p in web.iterdir() if p.is_file())
assert any(p.endswith('.html') for p in assets)
assert any(p.endswith('.js') for p in assets)
assert any(p.endswith('.css') for p in assets)
mapping=IndexMapping(64,'wheel-smoke-v1',{'category':'keyword','date':'timestamp','seq':'int64'})
v=np.zeros(64,dtype='f4');v[0]=1
other=np.zeros(64,dtype='f4');other[1]=1
date=2**53+1;seq=2**63-1
with tempfile.TemporaryDirectory(prefix='fission-wheel-smoke-') as tmp:
    root=Path(tmp)
    with ExitStack() as stack:
        indexes={n:stack.enter_context(AnchorIndex.create(root/n,64,ordered_fields=mapping.ordered_fields,
            cell_capacity=128,max_cells=4096,auto_pack_bytes=0)) for n in ('a','b')}
        for n,index in indexes.items():
            assert index.insert(v if n=='a' else other,{'category':'old','date':date,'seq':seq})==0
        group=stack.enter_context(AnchorSearchGroup(indexes,mappings={n:mapping for n in indexes},
            workers=2,max_requests=2,nprobe=16,rerank=32))
        where={'category':'old','date':{'eq':date},'seq':{'eq':seq}}
        result=group.search(v,top_k=10,where=where)
        assert [(h['index'],h['id']) for h in result['hits']]==[('a',0),('b',0)]
        indexes['a'].update(0,-v,{'category':'new','date':date+1,'seq':seq})
        assert [(h['index'],h['id']) for h in group.search(v,top_k=10,where=where)['hits']]==[('b',0)]
        added=indexes['a'].insert(v,{'category':'old','date':date,'seq':seq},idempotency_key='same')
        assert added==1
        assert indexes['a'].insert(v,{'category':'old','date':date,'seq':seq},idempotency_key='same')==added
        assert group.search(v,top_k=1,where=where)['hits'][0]['index']=='a'
        indexes['a'].delete(added);indexes['a'].delete(added)
        assert [(h['index'],h['id']) for h in group.search(v,top_k=10,where=where)['hits']]==[('b',0)]
        assert group.search(v,top_k=10,where={'category':'missing'})['hits']==[]
    path=root/'a'
    with AnchorIndex(path,path/'base.f16bin',residual_dir=path/'residual',live_dir=path/'live',
                     fission_cell_capacity=128,fission_max_cells=4096,auto_pack_bytes=0) as reopened:
        with reopened.context(nprobe=16,rerank=32) as query:
            ids,_,_=query.search(-v,where={'category':'new','date':{'eq':date+1},'seq':{'eq':seq}})
            assert list(ids)==[0]
output.write_text(json.dumps(dict(status='pass',native_library=_lib._name,experimental_global_route=False,
    wheel_assets=assets,checks=['namespace IDs','pattern search','exact timestamp beyond2**53',
    'int64max','vector+metadata update','context reuse after append','idempotent append',
    'idempotent deletion','empty filter','reopen']),indent=2)+'\n')
print(output)
