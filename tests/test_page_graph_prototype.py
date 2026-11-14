"""Page layout, scoring compatibility and direct-read checks, not perf assertions."""
import ctypes as C
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import numpy as np
import pytest

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('page_prototype',ROOT/'experiments/page_graph/run.py')
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)

@pytest.fixture(scope='module')
def built(tmp_path_factory):
    p=tmp_path_factory.mktemp('pagegraph');library=p/'prototype.so';module.compile(library)
    env=dict(os.environ,PYTHONPATH=str(ROOT/'scripts'),FISSIONDB_ANCHOR_LIBRARY=str(library),OPENBLAS_NUM_THREADS='1',OMP_NUM_THREADS='1')
    code=r'''
from pathlib import Path
import sys,json,numpy as np
from fissiondb import AnchorIndex
p=Path(sys.argv[1]);rng=np.random.default_rng(937);x=rng.normal(size=(2048,768)).astype('f4')
q=np.concatenate([x[[0,1,1500,2047]],rng.normal(size=(12,768)).astype('f4')]);np.save(p/'q.npy',q)
with AnchorIndex.create(p/'source',768,cell_capacity=256,max_cells=256,auto_pack_bytes=0) as idx:
 for i in range(0,len(x),128):idx.insert_batch(x[i:i+128],group_commit=True);idx.flush_fission()
 with idx.context(nprobe=256,rerank=64) as ctx:
  results=[]
  for v in q:
   ids,scores,_=ctx.search(v);results.append(dict(ids=ids.tolist(),scores=scores.tolist()))
 (p/'expected.json').write_text(json.dumps(results))
'''
    subprocess.run([sys.executable,'-c',code,str(p)],env=env,check=True,capture_output=True)
    out=p/'pages';out.mkdir();l=module.lib(library);source=p/'source';state=source/'live/fission.state';before=state.read_bytes()
    meta=(source/'meta.txt').read_text().split();assert l.pg_build(os.fsencode(state),os.fsencode(source/'live/fission.codes'),os.fsencode(out),int(meta[8]),int(meta[6]),2)==0
    assert state.read_bytes()==before
    return p,l

def test_restricted_rerank_and_readonly_reference_match_production(built):
    p,l=built;source=p/'source';expected=json.loads((p/'expected.json').read_text());meta=(source/'meta.txt').read_text().split()
    page=l.pg_open(os.fsencode(p/'pages'),os.fsencode(source/'live/live.log'));ref=l.pg_reference_open(os.fsencode(source),int(meta[8]),int(meta[6]));assert page and ref
    original={f:hashlib.sha256(f.read_bytes()).hexdigest() for f in (source/'live').iterdir() if f.is_file()}
    try:
        for qi,q in enumerate(np.load(p/'q.npy')):
            for mode,handle in [('page',page),('reference',ref)]:
                ids=np.empty(10,np.uint32);scores=np.empty(10,np.float32);st=module.Stats()
                if mode=='page':rc=l.pg_query(handle,q.ctypes.data,10000,4,8,64,ids.ctypes.data,scores.ctypes.data,C.byref(st))
                else:rc=l.pg_reference_query(handle,q.ctypes.data,256,64,ids.ctypes.data,scores.ctypes.data,C.byref(st))
                assert rc==10;assert ids.tolist()==expected[qi]['ids'];np.testing.assert_allclose(scores,expected[qi]['scores'],atol=2e-6,rtol=0)
                assert st.scored==4096 and st.rerank_reads==64
    finally:l.pg_close(page);l.pg_reference_close(ref)
    assert original=={f:hashlib.sha256(f.read_bytes()).hexdigest() for f in original}

def test_page_budget_and_corruption_are_enforced(built):
    p,l=built;out=p/'pages';q=np.load(p/'q.npy')[0];ids=np.empty(10,np.uint32);scores=np.empty(10,np.float32);st=module.Stats()
    handle=l.pg_open(os.fsencode(out),os.fsencode(p/'source/live/live.log'));assert handle
    try:
        assert l.pg_query(handle,q.ctypes.data,1,4,8,64,ids.ctypes.data,scores.ctypes.data,C.byref(st))==10
        assert st.pages==1 and st.bytes==8192 and st.scored<=64
    finally:l.pg_close(handle)
    # Corrupt every page header in a private tiny copy; no source writes.
    corrupt=p/'corrupt';corrupt.mkdir();(corrupt/'meta.bin').write_bytes((out/'meta.bin').read_bytes());data=bytearray((out/'pages.bin').read_bytes())
    for at in range(0,len(data),8192):data[at+24]^=1
    (corrupt/'pages.bin').write_bytes(data)
    handle=l.pg_open(os.fsencode(corrupt),os.fsencode(p/'source/live/live.log'));assert handle
    try:assert l.pg_query(handle,q.ctypes.data,1,4,8,64,ids.ctypes.data,scores.ctypes.data,C.byref(st))==-5
    finally:l.pg_close(handle)


def test_optional_diagnostics_do_not_change_results(built):
    p,l=built;q=np.load(p/'q.npy')[0]
    truth=np.array(json.loads((p/'expected.json').read_text())[0]['ids'],dtype=np.uint32)
    l.pg_set_truth.argtypes=[C.c_void_p,C.c_void_p];l.pg_diagnostics.argtypes=[C.c_void_p,C.c_void_p]
    handle=l.pg_open(os.fsencode(p/'pages'),os.fsencode(p/'source/live/live.log'));assert handle
    try:
        outputs=[]
        for enabled in (True,False):
            l.pg_set_truth(handle,truth.ctypes.data if enabled else None)
            ids=np.empty(10,np.uint32);scores=np.empty(10,np.float32);st=module.Stats()
            assert l.pg_query(handle,q.ctypes.data,10000,4,8,64,ids.ctypes.data,scores.ctypes.data,C.byref(st))==10
            counters=np.zeros(5,np.uint64);l.pg_diagnostics(handle,counters.ctypes.data)
            if enabled:
                assert counters[0]==1023 and counters[1]==1023
                assert counters[2]>0 and counters[3]>0
            else: assert not counters.any()
            outputs.append((ids,scores))
        np.testing.assert_array_equal(outputs[0][0],outputs[1][0])
        np.testing.assert_array_equal(outputs[0][1],outputs[1][1])
    finally:l.pg_close(handle)


def test_directory_all_pages_matches_reference(built):
    p,l=built
    assert l.pg_directory_build(os.fsencode(p/'pages'))==0
    handle=l.pg_directory_open(os.fsencode(p/'pages'),os.fsencode(p/'source/live/live.log'));assert handle
    expected=json.loads((p/'expected.json').read_text())
    try:
        for qi,q in enumerate(np.load(p/'q.npy')):
            ids=np.empty(10,np.uint32);scores=np.empty(10,np.float32);st=module.Stats()
            cells=int(np.fromfile(p/'pages/meta.bin',dtype='<u8',count=2)[1])
            assert l.pg_directory_query(handle,q.ctypes.data,cells,10000,64,ids.ctypes.data,scores.ctypes.data,C.byref(st))==10
            assert ids.tolist()==expected[qi]['ids'];np.testing.assert_allclose(scores,expected[qi]['scores'],atol=2e-6,rtol=0)
            assert st.scored==4096 and st.rerank_reads==64
    finally:l.pg_directory_close(handle)
