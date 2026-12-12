"""Opt-in frozen-anchor graph: actual insertion, exact ties and durable recovery.

Each test imports its separately built native library in a subprocess so the
normal module-global Fission library cannot silently replace the experiment.
"""
import os
from pathlib import Path
import platform
import struct
import subprocess
import sys

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope='module')
def frozen_graph_engine(tmp_path_factory):
    root = tmp_path_factory.mktemp('frozen-router')
    library = root / 'router.so'
    flags = ['-march=armv8.2-a+dotprod+fp16'] if platform.machine() == 'aarch64' else ['-march=x86-64']
    subprocess.run(['cc', '-O2', *flags, '-fPIC', '-shared', '-std=c11', '-fopenmp',
                    '-Wall', '-Wextra', '-Werror', '-Wno-unused-parameter', '-Wno-misleading-indentation',
                    '-DFISSIONDB_EXPERIMENTAL_FROZEN_ROUTING',
                    str(ROOT/'src/anchor.c'), str(ROOT/'src/anchor_live.c'),
                    str(ROOT/'experiments/frozen_ingest_graph/router.c'),
                    '-lm', '-fopenmp', '-luring', '-lroaring', '-lxxhash', '-lpthread', '-lcurl',
                    '-o', str(library)], check=True)
    x = np.random.default_rng(763).normal(size=(5120, 64)).astype('f4')
    x /= np.linalg.norm(x, axis=1, keepdims=True)
    x = x.astype('<f2')
    base = root/'base.f16bin'
    base.write_bytes(struct.pack('<II', *x.shape) + x.tobytes())
    index = root/'index'
    index.mkdir()
    subprocess.run([str(ROOT/'fissiondb-engine'), 'abuild', str(base), str(index), '64',
                    '--m', '2', '--eps', '999', '--tqbits', '1', '--seed', '52'],
                   check=True, capture_output=True, env=dict(os.environ, OMP_NUM_THREADS='1'))
    return library, index, base


SETUP = '''
import concurrent.futures,ctypes as C,os,sys,numpy as np
from pathlib import Path
from fissiondb import AnchorIndex
from fissiondb._anchor_native import _lib
root=Path(sys.argv[1]);index_path=Path(sys.argv[2]);base_path=Path(sys.argv[3])
prepare=_lib.anchor_index_experimental_frozen_prepare
prepare.argtypes=[C.c_void_p,C.c_uint32,C.c_uint32,C.c_uint32];prepare.restype=C.c_int
stats=_lib.anchor_index_experimental_frozen_stats
stats.argtypes=[C.c_void_p,C.POINTER(C.c_uint64)];stats.restype=C.c_int
route=_lib.anchor_index_experimental_frozen_route_pair
route.argtypes=[C.c_void_p,C.c_void_p,C.POINTER(C.c_uint32),C.POINTER(C.c_uint32),C.POINTER(C.c_uint64)];route.restype=C.c_int
def snapshot(idx):
    out=(C.c_uint64*12)();assert stats(idx._handle,out)==0;return list(out)
def pair(idx,q):
    a=(C.c_uint32*2)();b=(C.c_uint32*2)();d=C.c_uint64()
    assert route(idx._handle,q.ctypes.data,a,b,C.byref(d))==0
    return list(a),list(b),d.value
kwargs=dict(directory=index_path,base_path=base_path,live_dir=root/'live',auto_pack_bytes=0)
x=np.random.default_rng(177).normal(size=(128,64)).astype('f4')
'''


def run_code(fixture, tmp_path, code, *args):
    library, index, base = fixture
    env = dict(os.environ, PYTHONPATH=str(ROOT/'scripts'), FISSIONDB_ANCHOR_LIBRARY=str(library),
               OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1', FISSIONDB_INGEST_THREADS='1')
    result = subprocess.run([sys.executable, '-c', SETUP+code, str(tmp_path), str(index), str(base), *args],
                            env=env, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout+result.stderr


def test_exact_pairs_profiles_and_baseline_fallback(frozen_graph_engine, tmp_path):
    run_code(frozen_graph_engine,tmp_path,'''
with AnchorIndex(index_path,base_path) as idx:
    assert prepare(idx._handle,64,16,128)==0
    before=snapshot(idx);assert before[8]>0 and before[9]>0 and before[10]==1
    for q in x:
        a,b,d=pair(idx,q);assert a==b and d>=64,(a,b,d)
    assert prepare(idx._handle,32,16,128)==0
    after=snapshot(idx);assert after[9:11]==before[9:11] # ef-only change does not rebuild
    assert prepare(idx._handle,1,16,128)==-1
    assert snapshot(idx)[8]==before[8] # bad config preserves working graph
    assert prepare(idx._handle,0,0,0)==0
    assert snapshot(idx)[8]==0
    a,b,d=pair(idx,x[0]);assert a==b and d==0
with AnchorIndex(index_path,base_path,int8=False) as idx:
    assert prepare(idx._handle,64,16,128)==-1
    a,b,d=pair(idx,x[0]);assert a==b and d==0
''')


def test_multiwriter_batch_update_delete_and_replay(frozen_graph_engine, tmp_path):
    run_code(frozen_graph_engine,tmp_path,'''
with AnchorIndex(**kwargs) as idx:
    assert prepare(idx._handle,64,16,128)==0
    # These direct calls bypass the Python per-index writer lock and exercise
    # mutable graph scratch with genuinely concurrent C callers.
    _lib.anchor_index_insert.argtypes=[C.c_void_p,C.c_void_p,C.c_void_p,C.c_int,C.POINTER(C.c_uint32)]
    def write(i):
        doc=C.c_uint32();assert _lib.anchor_index_insert(idx._handle,x[i].ctypes.data,None,0,C.byref(doc))==0
        return doc.value
    with concurrent.futures.ThreadPoolExecutor(4) as pool:ids=list(pool.map(write,range(32)))
    assert sorted(ids)==list(range(5120,5152))
    batch=idx.insert_batch(x[32:96],group_commit=True)
    assert list(batch)==list(range(5152,5216))
    idx.update(17,x[97],{'kind':'changed'});idx.delete(ids[7]);idx.delete(ids[7])
    idx.set_metadata(ids[0],{'kind':'kept'})
    s=snapshot(idx);assert s[0]==34 and s[1]==97 and s[5]==97 and s[6]==0,s
    assert s[2]>0 and s[3]>0 and s[4]>0 and s[7]>=97*64,s
    with idx.context(nprobe=64,rerank=6000) as query:
        assert query.search(x[97],top_k=1)[0].tolist()==[17]
        got=query.search(x[7],top_k=100)[0].tolist();assert ids[7] not in got
    np.save(root/'ids.npy',ids)
with AnchorIndex(**kwargs) as idx:
    assert snapshot(idx)[8]==0 # graph is derived and absent on reopen
    assert idx.count==5216
    with idx.context(nprobe=64,rerank=6000) as query:
        assert query.search(x[97],top_k=1)[0].tolist()==[17]
        for i in [0,31]:assert query.search(x[i],top_k=1)[0].tolist()==[ids[i]]
        for i in [32,95]:assert query.search(x[i],top_k=1)[0].tolist()==[5120+i]
        assert ids[7] not in query.search(x[7],top_k=100)[0]
    assert prepare(idx._handle,64,16,128)==0
    idx.compact()
    with idx.context(nprobe=64,rerank=6000) as query:assert query.search(x[97],top_k=1)[0].tolist()==[17]
''')


def test_unclosed_tail_and_invalid_batch_never_publish(frozen_graph_engine, tmp_path):
    run_code(frozen_graph_engine,tmp_path,'''
idx=AnchorIndex(**kwargs);assert prepare(idx._handle,64,16,128)==0
idx.insert_batch(x[:64],group_commit=True)
# Invoke native batch with a late NaN: some routes finish, no append occurs.
_lib.anchor_index_insert_batch.argtypes=[C.c_void_p,C.c_int,C.c_void_p,C.c_void_p,C.c_void_p,C.c_void_p,C.c_void_p,C.POINTER(C.c_uint32),C.POINTER(C.c_int)]
bad=x[64:68].copy();bad[-1,0]=np.nan;ids=(C.c_uint32*4)();committed=C.c_int(-1)
assert _lib.anchor_index_insert_batch(idx._handle,4,bad.ctypes.data,None,None,None,None,ids,C.byref(committed))==-1
assert committed.value==0 and idx.count==5184
idx.update(5,x[90],{'kind':'updated'});idx.delete(5121)
os._exit(0)
''')
    run_code(frozen_graph_engine,tmp_path,'''
with AnchorIndex(**kwargs) as idx:
    assert idx.count==5184 and snapshot(idx)[8]==0
    with idx.context(nprobe=64,rerank=6000) as query:
        assert query.search(x[90],top_k=1)[0].tolist()==[5]
        assert query.search(x[63],top_k=1)[0].tolist()==[5183]
        assert 5121 not in query.search(x[1],top_k=100)[0]
''')


def test_tied_frozen_anchors_use_lowest_ids(frozen_graph_engine, tmp_path):
    run_code(frozen_graph_engine,tmp_path,'''
import shutil
copy=root/'tied-index';shutil.copytree(index_path,copy)
# All 64 anchors have the same valid 64d unit vector. The assignment contract
# must keep ascending IDs for float32-score ties, even with a tiny graph ef.
(copy/'anchors.bin').write_bytes(np.full((64,64),.125,dtype='<f4').tobytes())
with AnchorIndex(copy,base_path) as idx:
    for ef in [2,16,64]:
        assert prepare(idx._handle,ef,16,128)==0
        for q in x[:8]:
            a,b,d=pair(idx,q);assert a==b==[0,1],(a,b)
''')
