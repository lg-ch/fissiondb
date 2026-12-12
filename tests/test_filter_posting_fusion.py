"""Per-container fused OR, bounded pins, exact live overlay and ANN parity."""
import ctypes as C
import ctypes.util
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path

import pytest
from test_anchor_residual import residual

ROOT=Path(__file__).resolve().parents[1]
LIBRARY = None  # Optional fixture override; otherwise build this checkout.
import importlib.util
import sys

_BUILD_NAME = '_fission_filter_native_build'
if _BUILD_NAME not in sys.modules:
    _spec = importlib.util.spec_from_file_location(_BUILD_NAME, ROOT/'experiments/filter_native/build.py')
    _module = importlib.util.module_from_spec(_spec)
    sys.modules[_BUILD_NAME] = _module
    _spec.loader.exec_module(_module)
build_library = sys.modules[_BUILD_NAME].build_library

def selected_library():
    return LIBRARY if LIBRARY is not None else build_library('fusion')



@pytest.fixture(scope='module')
def native():
    lib=C.CDLL(str(selected_library()));void=C.c_void_p
    signatures={
        'anchor_live_open':([C.c_char_p,C.c_uint64,C.c_uint64,C.c_int,C.c_int,C.c_int],void),
        'anchor_live_close':([void],None),
        'anchor_live_read_lock':([void],C.c_int),'anchor_live_read_unlock':([void],None),
        'anchor_live_filter_cache_configure':([void,C.c_uint64],C.c_int),
        'anchor_live_filter_cache_bytes':([void],C.c_uint64),
        'anchor_live_filter_profiled':([void,C.POINTER(C.c_char_p),C.POINTER(C.c_int),C.c_int,void],void),
        'anchor_live_exclude_deleted':([void,void],None),
        'anchor_live_set_tags':([void,C.c_uint32,C.POINTER(C.c_char_p),C.c_int],C.c_int),
        'anchor_live_delete':([void,C.c_uint32],C.c_int),
    }
    for name,(args,result) in signatures.items():
        function=getattr(lib,name);function.argtypes=args;function.restype=result
    roaring=C.CDLL(ctypes.util.find_library('roaring'))
    roaring.roaring_bitmap_get_cardinality.argtypes=[void];roaring.roaring_bitmap_get_cardinality.restype=C.c_uint64
    roaring.roaring_bitmap_to_uint32_array.argtypes=[void,C.POINTER(C.c_uint32)]
    roaring.roaring_bitmap_free.argtypes=[void]
    return lib,roaring


def query(native,handle,groups):
    lib,roaring=native;flat=[key.encode() for group in groups for key in group]
    keys=(C.c_char_p*len(flat))(*flat);sizes=(C.c_int*len(groups))(*map(len,groups));profile=(C.c_uint64*40)()
    assert lib.anchor_live_read_lock(handle)==0
    try:
        result=lib.anchor_live_filter_profiled(handle,keys,sizes,len(groups),profile)
        if not result:return None,list(profile)
        lib.anchor_live_exclude_deleted(handle,result)
        count=roaring.roaring_bitmap_get_cardinality(result);ids=(C.c_uint32*count)()
        roaring.roaring_bitmap_to_uint32_array(result,ids);roaring.roaring_bitmap_free(result)
        return list(ids),list(profile)
    finally:lib.anchor_live_read_unlock(handle)


def fixture(native,tmp_path):
    from test_fission_base_tags_delivery import write_base_tags
    lib,_=native;live=tmp_path/'live';n=196675
    handle=lib.anchor_live_open(str(live).encode(),12345,n,8,2,1);assert handle;lib.anchor_live_close(handle)
    data={'a':list(range(0,n,2)), 'b':list(range(1,n,3)),
          'c':list(range(65530,131079)), 'alias-a':list(range(0,n,2)),
          'sparse':[0,63,64,65535,65536,131072,196674]}
    write_base_tags(live/'base-tags.bin',data,n,12345)
    return live,data,n


def test_cache_hits_aliases_live_changes_reopen_and_concurrency(native,tmp_path):
    lib,_=native;live,data,n=fixture(native,tmp_path)
    handle=lib.anchor_live_open(str(live).encode(),12345,n,8,2,1);assert handle
    try:
        assert lib.anchor_live_filter_cache_configure(handle,1_000_000)==0
        groups=[['a','b','alias-a'],['c']]
        expected=sorted((set(data['a'])|set(data['b']))&set(data['c']))
        first,p=query(native,handle,groups);assert first==expected
        assert p[32:34]==[1,268435456] and 0<p[34]<=p[33] and p[35]>0 and p[36]==0 and p[39]>0
        assert p[20]==1 and p[21]==1_000_000 and 0<p[22]<=p[21]
        assert p[24]>0 and p[27]>0 and p[28]>0 and (p[31]>0 or p[39]>0)
        second,p=query(native,handle,groups);assert second==expected
        assert p[23]>0 and p[24]==p[27]==p[28]==0 and p[3]==p[4]==0
        assert lib.anchor_live_filter_cache_bytes(handle)==p[22]
        keys=(C.c_char_p*2)(b'a',b'c');assert lib.anchor_live_set_tags(handle,1,keys,2)==0
        assert lib.anchor_live_delete(handle,65536)==0
        expected=sorted((set(expected)|{1})-{65536})
        assert query(native,handle,groups)[0]==expected
        def concurrent(i):
            actual,profile=query(native,handle,groups if i%2 else [['sparse']])
            wanted=expected if i%2 else sorted(set(data['sparse'])-{65536})
            assert actual==wanted and profile[22]<=profile[21]
            return actual
        with ThreadPoolExecutor(max_workers=4) as pool:list(pool.map(concurrent,range(40)))
        assert query(native,handle,[[],['a']])[0]==[]
        assert query(native,handle,[['absent']])[0]==[]
    finally:lib.anchor_live_close(handle)
    handle=lib.anchor_live_open(str(live).encode(),12345,n,8,2,1);assert handle
    try:
        assert lib.anchor_live_filter_cache_bytes(handle)==0
        assert lib.anchor_live_filter_cache_configure(handle,1_000_000)==0
        assert query(native,handle,groups)[0]==expected
    finally:lib.anchor_live_close(handle)


def test_eviction_tiny_budget_and_corrupt_source_fail_closed(native,tmp_path):
    lib,_=native;live,data,n=fixture(native,tmp_path)
    handle=lib.anchor_live_open(str(live).encode(),12345,n,8,2,1);assert handle
    try:
        assert lib.anchor_live_filter_cache_configure(handle,1)==0
        ids,p=query(native,handle,[['a']]);assert ids==data['a'] and p[22]==0 and p[26]==1
        assert lib.anchor_live_filter_cache_configure(handle,1_000_000)==0
        ids,p=query(native,handle,[['a']]);one=p[22];assert one>1
        assert lib.anchor_live_filter_cache_configure(handle,one+1024)==0
        assert query(native,handle,[['a']])[0]==data['a']
        ids,p=query(native,handle,[['b']]);assert ids==data['b'] and p[25]>=1 and p[22]<=p[21]
        assert lib.anchor_live_filter_cache_configure(handle,0)==0
        ids,p=query(native,handle,[['a']]);assert ids==data['a'] and p[22]==0 and p[26]==1
        assert lib.anchor_live_filter_cache_configure(handle,1_000_000)==0
        assert query(native,handle,[['a']])[0]==data['a']
        path=live/'base-tags.bin'
        path.chmod(0o600)  # Deliberately corrupt this disposable test fixture.
        with path.open('r+b') as stream:stream.seek(-1,os.SEEK_END);stream.write(b'\xff');stream.flush();os.fsync(stream.fileno())
        assert query(native,handle,[['a']])[0] is None
    finally:lib.anchor_live_close(handle)


def test_candidate_matches_native_a2_ids_scores_candidates_crud_and_reopen(residual,tmp_path):
    import ast
    from test_frozen_filter_mask import run_code
    tree=ast.parse((ROOT/'tests/test_frozen_filter_mask.py').read_text())
    function=next(node for node in tree.body if isinstance(node,ast.FunctionDef) and
                  node.name=='test_filters_crud_snapshot_and_reopen_exactly_match')
    code=next(node.value.value for node in function.body if isinstance(node,ast.Assign) and
              any(isinstance(target,ast.Name) and target.id=='code' for target in node.targets))
    setup='''
cache_api=getattr(_lib,'anchor_index_experimental_filter_cache',None)
cache_get=getattr(_lib,'anchor_query_experimental_filter_cache_stats',None)
cache_rows=[]
if cache_api:
    cache_api.argtypes=[C.c_void_p,C.c_uint64];cache_api.restype=C.c_int
    cache_get.argtypes=[C.c_void_p,C.POINTER(C.c_uint64)];cache_get.restype=C.c_int
    old_context=AnchorIndex.context
    def configured(self,*args,**kwargs):
        if not getattr(self,'_test_cache_configured',False):
            assert cache_api(self._handle,1_000_000_000)==0
            self._test_cache_configured=True
        query=old_context(self,*args,**kwargs)
        assert cache_api(self._handle,0)==-1
        before=(C.c_uint64*12)(*([123]*12))
        assert cache_get(query._handle,before)==-1 and list(before)==[123]*12
        return query
    AnchorIndex.context=configured
    fusion_get=getattr(_lib,'anchor_query_experimental_filter_fusion_stats',None)
    if fusion_get:
        fusion_get.argtypes=[C.c_void_p,C.POINTER(C.c_uint64)];fusion_get.restype=C.c_int
    old_answer=answer
    def answer(query,*args,**kwargs):
        result=old_answer(query,*args,**kwargs)
        counters=(C.c_uint64*12)();assert cache_get(query._handle,counters)==0
        assert counters[0]==1 and counters[1]==1_000_000_000 and counters[2]<=counters[1]
        cache_rows.append(list(counters))
        if fusion_get:
            fusion=(C.c_uint64*8)();assert fusion_get(query._handle,fusion)==0
            assert fusion[0]==1 and fusion[1]==268435456 and fusion[2]<=fusion[1]
        return result
'''
    finish="""
result['cache_rows']=cache_rows
(root/'result.json').write_text(json.dumps(result))
"""
    baseline=build_library('baseline')
    before=run_code(baseline,'mask',residual,tmp_path/'baseline',setup+code+finish)
    after=run_code(selected_library(),'mask',residual,tmp_path/'candidate',setup+code+finish)
    assert before['stages']==after['stages']
    assert before['journal_sha256']==after['journal_sha256']
    assert any(row[3]>0 and row[7]==0 for row in after['cache_rows'])
    assert any(row[4]>0 and row[7]>0 for row in after['cache_rows'])


def test_fused_container_boundaries_sparse_runs_and_budget_zero(native,tmp_path):
    lib,_=native;live,data,n=fixture(native,tmp_path)
    handle=lib.anchor_live_open(str(live).encode(),12345,n,8,2,1);assert handle
    try:
        assert lib.anchor_live_filter_cache_configure(handle,0)==0
        for groups in ([['sparse','c']], [['a','b','c','sparse','alias-a']], [['sparse','b'],['c','a']], [['sparse','alias-a'],['a','b']]):
            wanted=set(range(n))
            for group in groups:wanted &= set().union(*(set(data[key]) for key in group))
            actual,p=query(native,handle,groups)
            assert actual==sorted(wanted)
            assert p[22]==0 and p[26]>0 and p[35]==len(groups) and p[36]==0
            assert 0<p[34]<=p[33] and p[37]+p[38]>0
    finally:lib.anchor_live_close(handle)
