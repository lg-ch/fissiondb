"""Experimental compile-time route under live fissions and recovery."""
import os
from pathlib import Path
import subprocess
import sys
import pytest
from test_ingest_graph_prototype import module
ROOT=Path(__file__).resolve().parents[1]

@pytest.fixture(scope='module',params=[(16,128,128),(32,192,512)])
def engine(tmp_path_factory,request):
    degree,build_ef,ef=request.param
    return module.compile_engine(tmp_path_factory.mktemp('engine')/'graph.so',ef=ef,min_cells=64,degree=degree,build_ef=build_ef)

@pytest.mark.parametrize('threads',[1,4])
def test_graph_ingestion_fission_search_update_and_reopen(tmp_path,engine,threads):
    code=r'''
import concurrent.futures,ctypes as C,json,numpy as np
from pathlib import Path
from fissiondb import AnchorIndex
from fissiondb._anchor_native import _lib
root=Path(__import__('sys').argv[1]);rng=np.random.default_rng(507)
x=rng.normal(size=(6400,128)).astype('f4');q=x[6300]+.001*rng.normal(size=128).astype('f4')
_lib.anchor_index_experimental_graph_stats.argtypes=[C.c_void_p,C.POINTER(C.c_uint64)]
_lib.anchor_index_experimental_graph_stats.restype=C.c_int
with AnchorIndex.create(root,128,cell_capacity=64,max_cells=512,auto_pack_bytes=0) as idx:
    for start in range(0,len(x),128):
        idx.insert_batch(x[start:start+128],group_commit=True)
        if start%1024==0:idx.flush_fission()
    idx.flush_fission();stats=(C.c_uint64*4)()
    assert _lib.anchor_index_experimental_graph_stats(idx._handle,stats)==0
    assert stats[0]>0 and stats[1]>0 and stats[3]>stats[1], (list(stats),idx.fission_stats)
    query=idx.context(nprobe=512,rerank=8000)
    assert query.search(q,top_k=1)[0].tolist()==[6300]
    def reading(_):
        with idx.context(nprobe=512,rerank=8000) as ctx:
            for i in range(3):assert ctx.search(x[6200+i],top_k=1)[0].tolist()==[6200+i]
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        task=pool.submit(reading,0)
        for i in range(10):idx.insert(x[i]+.01*rng.normal(size=128).astype('f4'))
        task.result()
    idx.update(17,q);idx.delete(6300);idx.flush_fission()
    expected=query.search(q);assert expected[0][0]==17 and 6300 not in expected[0]
    query.close();idx.pack_live()
with AnchorIndex(root,root/'base.f16bin',residual_dir=root/'residual',live_dir=root/'live',auto_pack_bytes=0) as idx:
    idx.flush_fission()
    with idx.context(nprobe=512,rerank=8000) as ctx:
        got=ctx.search(q);np.testing.assert_array_equal(got[0],expected[0]);np.testing.assert_array_equal(got[1],expected[1])
    idx.compact()
    with idx.context(nprobe=512,rerank=8000) as ctx:assert ctx.search(q,top_k=1)[0].tolist()==[17]
print(json.dumps(dict(graph_bytes=int(stats[0]),graph_routes=int(stats[1]),full_scan_routes=int(stats[2]))))
'''
    env=dict(os.environ,PYTHONPATH=str(ROOT/'scripts'),FISSIONDB_ANCHOR_LIBRARY=str(engine),FISSIONDB_INGEST_THREADS=str(threads),OPENBLAS_NUM_THREADS='1',OMP_NUM_THREADS='1')
    result=subprocess.run([sys.executable,'-c',code,str(tmp_path/'db')],env=env,capture_output=True,text=True,timeout=120)
    assert result.returncode==0,result.stdout+result.stderr


def test_unclosed_graph_routed_tail_recovers_documents(tmp_path,engine):
    code=r'''
import os,sys,numpy as np
from pathlib import Path
from fissiondb import AnchorIndex
root=Path(sys.argv[1]);x=np.random.default_rng(911).normal(size=(6400,64)).astype('f4')
if sys.argv[2]=='write':
    idx=AnchorIndex.create(root,64,cell_capacity=64,max_cells=512,auto_pack_bytes=0)
    for start in range(0,len(x),128):
        idx.insert_batch(x[start:start+128],group_commit=True)
        if start<=3072 and start%512==0:idx.flush_fission()
        if start==3072:idx.pack_live()
    os._exit(0)
with AnchorIndex(root,root/'base.f16bin',residual_dir=root/'residual',live_dir=root/'live',auto_pack_bytes=0) as idx:
    idx.flush_fission();assert idx.count==6400
    with idx.context(nprobe=512,rerank=8000) as q:
        for i in [0,3000,4000,6399]:assert q.search(x[i],top_k=1)[0].tolist()==[i]
'''
    env=dict(os.environ,PYTHONPATH=str(ROOT/'scripts'),FISSIONDB_ANCHOR_LIBRARY=str(engine),FISSIONDB_INGEST_THREADS='1',OPENBLAS_NUM_THREADS='1',OMP_NUM_THREADS='1')
    for phase in ['write','recover']:
        result=subprocess.run([sys.executable,'-c',code,str(tmp_path/'db'),phase],env=env,capture_output=True,text=True,timeout=120)
        assert result.returncode==0,result.stdout+result.stderr


def test_default_gate_avoids_graph_for_small_collections(tmp_path):
    library=module.compile_engine(tmp_path/'graph-default.so')
    code=r'''
import ctypes as C,sys,numpy as np
from pathlib import Path
from fissiondb import AnchorIndex
from fissiondb._anchor_native import _lib
x=np.random.default_rng(129).normal(size=(4096,64)).astype('f4')
with AnchorIndex.create(Path(sys.argv[1]),64,cell_capacity=64,max_cells=512,auto_pack_bytes=0) as idx:
    for i in range(0,len(x),128):idx.insert_batch(x[i:i+128],group_commit=True);idx.flush_fission()
    _lib.anchor_index_experimental_graph_stats.argtypes=[C.c_void_p,C.POINTER(C.c_uint64)]
    stats=(C.c_uint64*4)();assert _lib.anchor_index_experimental_graph_stats(idx._handle,stats)==0
    assert list(stats[:3])==[0,0,4096],list(stats)
'''
    env=dict(os.environ,PYTHONPATH=str(ROOT/'scripts'),FISSIONDB_ANCHOR_LIBRARY=str(library),FISSIONDB_INGEST_THREADS='1',OPENBLAS_NUM_THREADS='1',OMP_NUM_THREADS='1')
    result=subprocess.run([sys.executable,'-c',code,str(tmp_path/'db')],env=env,capture_output=True,text=True,timeout=120)
    assert result.returncode==0,result.stdout+result.stderr
