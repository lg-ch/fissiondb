"""Run only after the parent releases the product-source freeze."""
from pathlib import Path
import os,subprocess,sys
from test_anchor_residual import residual
from test_frozen_filter_mask import run_code
ROOT=Path(__file__).resolve().parents[4]
LIBRARY=ROOT/'work/production-scale-20261211/filtering/native-a7/libfissiondb_anchor.so'


def test_public_constructor_lifecycle_and_http_crud(residual,tmp_path):
    code=r'''
from test_ordered_rank_inplace import sidecar
from fissiondb._ordered_meta import key as sortable_key
from serve_anchors import AnchorServer
from urllib.request import Request,urlopen
import threading
prepare_metadata();source=root/'live/base-tags.bin';fp=struct.unpack_from('<Q',source.read_bytes(),24)[0]
values={int.from_bytes(sortable_key(START,'timestamp'),'big'):list(range(4500)),
        int.from_bytes(sortable_key(START+1,'timestamp'),'big'):list(range(4500,5120))}
rank=sidecar(source,root/'rank.bin','published_at','timestamp',values,5120,fp)
options=dict(ordered_rank_path=rank,ordered_rank_memory_bytes=1500000000,
             metadata_cache_bytes=268435456,ordered_rank_threads=4)
for invalid in [0,-1,5]:
    try:AnchorIndex(**kwargs,**dict(options,ordered_rank_threads=invalid))
    except ValueError:pass
    else:raise AssertionError('Invalidworker countaccepted')
with AnchorIndex(**kwargs,**options) as index:
    assert index.ordered_rank_threads==4
    cfg=index.metadata_search_configuration
    assert cfg['ordered_rank_threads']==4 and cfg['ordered_rank_limit_bytes']==1500000000
    assert cfg['posting_cache_limit_bytes']==268435456 and cfg['index_owned_bytes']>=rank.stat().st_size
    with index.context(nprobe=32,rerank=400,memory_bytes=64000000) as query:
        initial=answer(query,x[1],where=all_filter)
        assert initial['ids'][0]==1 and initial['snapshot']['filter_cardinality']==5120
        for change in (lambda:index.set_ordered_rank_threads(1),lambda:index.use_ordered_rank(None),lambda:index.cache_base_metadata(0)):
            try:change()
            except ValueError:pass
            else:raise AssertionError('Contextconfigurationguardmissing')
    index.set_ordered_rank_threads(1);assert index.ordered_rank_threads==1
    index.set_ordered_rank_threads(4)
    server=AnchorServer(('127.0.0.1',0),index,workers=1,nprobe=32,rerank=400,memory_bytes=64000000)
    thread=threading.Thread(target=server.serve_forever);thread.start()
    endpoint='http://127.0.0.1:'+str(server.server_address[1])
    try:
        with urlopen(endpoint+'/health',timeout=10) as response:assert json.load(response)['status']=='ok'
        request=Request(endpoint+'/search',data=json.dumps({'qvec':x[1].tolist(),'top_k':10,'where':all_filter}).encode(),headers={'Content-Type':'application/json'})
        with urlopen(request,timeout=10) as response:
            served=json.load(response);assert served['ids'][0]==1
        # Mutations use the public product API while the HTTP reusablecontext lives.
        new=index.insert(-x[4090],metadata());assert new==5120
        index.update(new,-x[4091],metadata('b',START+1));index.set_metadata(1,metadata('b',START+1))
        index.delete(new);assert index.count==5121
        def post(path,body):
            request=Request(endpoint+path,data=json.dumps(body).encode(),headers={'Content-Type':'application/json'})
            with urlopen(request,timeout=10) as response:return json.load(response)
        http_id=post('/insert',{'vec':(-x[4092]).tolist(),'metadata':metadata()})['doc_id']
        assert http_id==5121
        assert post('/update',{'doc_id':http_id,'vec':(-x[4093]).tolist(),'metadata':metadata('b',START+1)})['updated']==http_id
        assert post('/metadata',{'doc_id':1,'metadata':metadata('a',START)})['updated']==1
        assert post('/delete',{'doc_id':http_id})['deleted']==http_id
        assert index.count==5122
        request=Request(endpoint+'/search',data=json.dumps({'qvec':(-x[4091]).tolist(),'top_k':10,'where':all_filter}).encode(),headers={'Content-Type':'application/json'})
        with urlopen(request,timeout=10) as response:assert new not in json.load(response)['ids']
    finally:server.shutdown();server.server_close();thread.join()
    index.use_ordered_rank(None);assert index.ordered_rank_threads==0
    index.cache_base_metadata(0);assert index.metadata_search_configuration['posting_cache_limit_bytes']==0
with AnchorIndex(**kwargs,**options) as index:assert index.ordered_rank_threads==4 and index.count==5122
bad=root/'bad.bin';bad.write_bytes(b'broken')
try:AnchorIndex(**kwargs,**dict(options,ordered_rank_path=bad))
except OSError:pass
else:raise AssertionError('Badsidecar accepted')
with AnchorIndex(**kwargs,**options) as index:assert index.count==5122
(root/'result.json').write_text(json.dumps({'public_api':True,'http_search':True,'crud_reopen':True,'failure_cleanup':True}))
'''
    assert all(run_code(LIBRARY,'mask',residual,tmp_path/'product',code).values())


def test_cli_flags_and_old_library_actionable_capability(residual,tmp_path):
    env=dict(os.environ,PYTHONPATH=str(ROOT/'scripts'),FISSIONDB_ANCHOR_LIBRARY=str(LIBRARY),OPENBLAS_NUM_THREADS='1',OMP_NUM_THREADS='1')
    p=subprocess.run([sys.executable,str(ROOT/'scripts/serve_anchors.py'),'--help'],env=env,capture_output=True,text=True,timeout=10)
    assert p.returncode==0,p.stderr
    for flag in ['--ordered-rank-path','--ordered-rank-threads','--metadata-cache-bytes','--ordered-rank-memory-bytes']:assert flag in p.stdout
    old=ROOT/'work/production-scale-20261210/filtering/native-a2/libfissiondb_anchor.so'
    code=r'''
prepare_metadata()
try:AnchorIndex(**kwargs,ordered_rank_path=root/'irrelevant.bin')
except RuntimeError as exc:assert 'FISSIONDB_ANCHOR_LIBRARY' in str(exc)
else:raise AssertionError('Missingcapability silentlyignored')
with AnchorIndex(**kwargs) as index:assert index.count==5120
(root/'result.json').write_text(json.dumps({'capability_rejected':True,'default_still_works':True}))
'''
    assert all(run_code(old,'mask',residual,tmp_path/'old',code).values())
