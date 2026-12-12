"""Exact rank-BSI groups, current live overlay and corruption rejection."""
import ctypes as C
import ctypes.util
import json
from pathlib import Path
import struct
import numpy as np
import pytest
from test_anchor_residual import residual
from test_filter_posting_fusion import native as fusion_native
from test_fission_base_tags_delivery import write_base_tags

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
    return LIBRARY if LIBRARY is not None else build_library('ordered-parallel')



def xxh(data):
    lib=C.CDLL(ctypes.util.find_library('xxhash'));f=lib.XXH64
    f.argtypes=[C.c_void_p,C.c_size_t,C.c_uint64];f.restype=C.c_uint64
    return f(data,len(data),0)


def sidecar(source,out,field,kind,values,n,fingerprint):
    """Independent tiny-fixture serializer. values maps sortable uint64 to IDs."""
    source_header=struct.unpack('<8s9Q',source.read_bytes()[:80])
    keys=sorted(values);bits=len(keys).bit_length();blocks=(n+65535)//65536
    ranks=np.zeros(blocks*65536,dtype=np.uint32)
    for i,key in enumerate(keys,1):
        ids=np.asarray(values[key],dtype=np.uint32);assert not np.any(ranks[ids]);ranks[ids]=i
    data=bytearray();checks=[]
    for bi in range(blocks):
        rows=ranks[bi*65536:(bi+1)*65536]
        block=bytearray(np.packbits(rows!=0,bitorder='little').tobytes())
        for bit in range(bits):block.extend(np.packbits((rows>>bit)&1,bitorder='little').tobytes())
        checks.append(xxh(bytes(block)));data.extend(block)
    dictionary=struct.pack('<'+'Q'*len(keys),*keys);checksums=struct.pack('<'+'Q'*blocks,*checks)
    start=(512+len(dictionary)+len(checksums)+4095)&~4095
    fields=[1,512,n,fingerprint,source_header[9],source_header[6],source_header[8],len(keys),bits,16,blocks,(bits+1)*8192,
            512,len(dictionary),512+len(dictionary),len(checksums),start,len(data),start+len(data),xxh(dictionary),xxh(checksums),0,int(np.count_nonzero(ranks)),0]
    def header():return struct.pack('<8s24Q128s16s21Q',b'FISORD01',*fields,field.encode(),kind.encode(),*([0]*21))
    fields[21]=xxh(header());out.write_bytes(header()+dictionary+checksums+bytes(start-512-len(dictionary)-len(checksums))+data)
    return out


@pytest.fixture(scope='module')
def native():
    import test_filter_posting_fusion as common
    original=common.LIBRARY;common.LIBRARY=selected_library()
    try:lib,roaring=fusion_native.__wrapped__()
    finally:common.LIBRARY=original
    lib.anchor_live_ordered_rank_configure.argtypes=[C.c_void_p,C.c_char_p,C.c_uint64];lib.anchor_live_ordered_rank_configure.restype=C.c_int
    lib.anchor_live_ordered_rank_bytes.argtypes=[C.c_void_p];lib.anchor_live_ordered_rank_bytes.restype=C.c_uint64
    lib.anchor_live_ordered_rank_threads_configure.argtypes=[C.c_void_p,C.c_int];lib.anchor_live_ordered_rank_threads_configure.restype=C.c_int
    lib.anchor_live_ordered_rank_threads_get.argtypes=[C.c_void_p];lib.anchor_live_ordered_rank_threads_get.restype=C.c_int
    return lib,roaring


def query(native,handle,groups):
    lib,roaring=native;flat=[key.encode() for group in groups for key in group]
    keys=(C.c_char_p*len(flat))(*flat);sizes=(C.c_int*len(groups))(*map(len,groups));profile=(C.c_uint64*56)()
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
    from fissiondb._anchor_ordered import encode
    from fissiondb._ordered_meta import key
    lib,_=native;live=tmp_path/'live';n=131139;fingerprint=12345
    handle=lib.anchor_live_open(str(live).encode(),fingerprint,n,8,2,1);assert handle;lib.anchor_live_close(handle)
    data={'category:even':list(range(0,n,2)),'category:quarter':list(range(0,n,4))};values={}
    scalars=[-(1<<63),-65,-1,0,63,64,(1<<63)-1]
    for rank,value in enumerate(scalars):
        ids=[i for i in range(rank,n,7) if i%11];values[int.from_bytes(key(value,'int64'),'big')]=ids
        for tag in encode({'seq':value},{'seq':'int64'}):data.setdefault(tag,[]).extend(ids)
    write_base_tags(live/'base-tags.bin',data,n,fingerprint)
    path=sidecar(live/'base-tags.bin',tmp_path/'rank.bin','seq','int64',values,n,fingerprint)
    return live,data,n,path,scalars


def test_all_prefixes_ranges_missing_and_live_reopen(native,tmp_path):
    from fissiondb._anchor_ordered import compile as compile_where,encode
    lib,_=native;live,data,n,path,scalars=fixture(native,tmp_path)
    handle=lib.anchor_live_open(str(live).encode(),12345,n,8,2,1);assert handle
    try:
        assert lib.anchor_live_filter_cache_configure(handle,268435456)==0
        assert lib.anchor_live_ordered_rank_configure(handle,str(path).encode(),path.stat().st_size-1)==-1
        assert lib.anchor_live_ordered_rank_configure(handle,str(path).encode(),1500000000)==0
        assert lib.anchor_live_ordered_rank_bytes(handle)>=path.stat().st_size
        for tag,ids in data.items():
            actual,p=query(native,handle,[[tag]]);assert actual==sorted(ids)
            if tag.startswith('#ord:'):assert p[40]==1 and p[43]==1 and p[44]==0
        for lo,hi in [(-66,65),(-1,64),(0,0),(-(1<<63),(1<<63)-1),(2,62),(64,63)]:
            groups=[compile_where({'seq':{'range':[lo,hi]}},{'seq':'int64'})[0]]
            actual,p=query(native,handle,groups)
            wanted=sorted(i for value in scalars if lo<=value<=hi for i in data[encode({'seq':value},{'seq':'int64'})[-1]])
            assert actual==wanted
            if lo<=hi:assert p[43]==1
        groups=[compile_where({'seq':{'gte':-1,'lte':64}},{'seq':'int64'})[0]]
        expected=query(native,handle,groups)[0]
        keys=encode({'seq':1},{'seq':'int64'});raw=(C.c_char_p*len(keys))(*(key.encode() for key in keys))
        assert lib.anchor_live_set_tags(handle,0,raw,len(keys))==0
        assert lib.anchor_live_delete(handle,64)==0
        actual,p=query(native,handle,groups);assert actual==sorted((set(expected)|{0})-{64}) and p[43]==1
        mixed=[groups[0]+['category:even']]
        assert query(native,handle,mixed)[0]==sorted((set(actual)|set(data['category:even']))-{64})
    finally:lib.anchor_live_close(handle)
    handle=lib.anchor_live_open(str(live).encode(),12345,n,8,2,1);assert handle
    try:
        assert lib.anchor_live_ordered_rank_configure(handle,str(path).encode(),1500000000)==0
        assert query(native,handle,groups)[0]==actual
    finally:lib.anchor_live_close(handle)


def test_discontinuous_fallback_and_concurrent_contexts(native,tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from fissiondb._anchor_ordered import compile as compile_where
    lib,_=native;live,data,n,path,_=fixture(native,tmp_path)
    handle=lib.anchor_live_open(str(live).encode(),12345,n,8,2,1);assert handle
    try:
        assert lib.anchor_live_ordered_rank_configure(handle,str(path).encode(),1500000000)==0
        gaps=[compile_where({'seq':{'in':[-65,64]}},{'seq':'int64'})[0]]
        before=query(native,handle,gaps)
        assert before[1][44]==1 and before[1][43]==0
        groups=[compile_where({'seq':{'gte':-1,'lte':64}},{'seq':'int64'})[0]]
        expected=query(native,handle,groups)[0]
        def read(i):
            ids,p=query(native,handle,groups);assert ids==expected and p[42:45]==[1,1,0]
        with ThreadPoolExecutor(max_workers=4) as pool:list(pool.map(read,range(20)))
        assert lib.anchor_live_ordered_rank_configure(handle,None,0)==0
        assert query(native,handle,gaps)[0]==before[0]
    finally:lib.anchor_live_close(handle)


def test_corruption_and_stale_identity_fail_closed(native,tmp_path):
    lib,_=native;live,_,n,path,_=fixture(native,tmp_path)
    handle=lib.anchor_live_open(str(live).encode(),12345,n,8,2,1);assert handle
    try:
        original=path.read_bytes()
        for label,offset in [('header',16),('dictionary',512),('checksums',568),('data',len(original)-2)]:
            bad=tmp_path/(label+'.bin');changed=bytearray(original);changed[offset]^=1;bad.write_bytes(changed)
            assert lib.anchor_live_ordered_rank_configure(handle,str(bad).encode(),1500000000)==-1
        assert lib.anchor_live_ordered_rank_configure(handle,str(path).encode(),1500000000)==0
        with path.open('r+b') as out:out.seek(-1,2);out.write(b'\x80');out.flush()
        assert query(native,handle,[['#ord:seq:int64:0:']])[0] is None
    finally:lib.anchor_live_close(handle)


def test_native_ann_crud_fission_and_reopen_parity(residual,tmp_path):
    import ast
    from test_frozen_filter_mask import run_code
    tree=ast.parse((ROOT/'tests/test_frozen_filter_mask.py').read_text())
    function=next(node for node in tree.body if isinstance(node,ast.FunctionDef) and node.name=='test_filters_crud_snapshot_and_reopen_exactly_match')
    code=next(node.value.value for node in function.body if isinstance(node,ast.Assign) and
              any(isinstance(target,ast.Name) and target.id=='code' for target in node.targets))
    setup='''
from test_ordered_rank_parallel import sidecar
from fissiondb._ordered_meta import key as sortable_key
old_prepare=prepare_metadata
rank_rows=[]
def prepare_metadata():
    old_prepare()
    source=root/'live/base-tags.bin';fp=struct.unpack_from('<Q',source.read_bytes(),24)[0]
    values={int.from_bytes(sortable_key(START,'timestamp'),'big'):list(range(4500)),
            int.from_bytes(sortable_key(START+1,'timestamp'),'big'):list(range(4500,5120))}
    sidecar(source,root/'rank.bin','published_at','timestamp',values,5120,fp)
rank_set=getattr(_lib,'anchor_index_experimental_ordered_rank',None)
rank_get=getattr(_lib,'anchor_query_experimental_ordered_rank_stats',None)
if rank_set:
    rank_set.argtypes=[C.c_void_p,C.c_char_p,C.c_uint64];rank_set.restype=C.c_int
    rank_get.argtypes=[C.c_void_p,C.POINTER(C.c_uint64)];rank_get.restype=C.c_int
    parallel_set=_lib.anchor_index_experimental_ordered_rank_threads
    parallel_set.argtypes=[C.c_void_p,C.c_int];parallel_set.restype=C.c_int
    parallel_get=_lib.anchor_query_experimental_ordered_rank_parallel_stats
    parallel_get.argtypes=[C.c_void_p,C.POINTER(C.c_uint64)];parallel_get.restype=C.c_int
    old_context=AnchorIndex.context
    def attached(self,*args,**kwargs):
        if not getattr(self,'_test_rank_attached',False):
            assert rank_set(self._handle,str(root/'rank.bin').encode(),1500000000)==0
            assert parallel_set(self._handle,4)==0
            self._test_rank_attached=True
        query=old_context(self,*args,**kwargs)
        assert rank_set(self._handle,None,0)==-1
        assert parallel_set(self._handle,1)==-1
        counters=(C.c_uint64*12)(*([123]*12))
        assert rank_get(query._handle,counters)==-1 and list(counters)==[123]*12
        return query
    AnchorIndex.context=attached
    old_answer=answer
    def answer(query,*args,**kwargs):
        result=old_answer(query,*args,**kwargs)
        counters=(C.c_uint64*12)();assert rank_get(query._handle,counters)==0
        assert counters[0]==1 and counters[1]>0 and counters[10]>0
        actual=(C.c_uint64*4)();assert parallel_get(query._handle,actual)==0
        assert actual[0]==1 and actual[1]==4
        if counters[5]>0:assert actual[2]==4 and actual[3]==counters[5]
        else:assert actual[2]==actual[3]==0
        rank_rows.append(list(counters));return result
'''
    finish="""
result['rank_rows']=rank_rows
(root/'result.json').write_text(json.dumps(result))
"""
    baseline=build_library('baseline')
    old=run_code(baseline,'mask',residual,tmp_path/'old',setup+code+finish)
    new=run_code(selected_library(),'mask',residual,tmp_path/'new',setup+code+finish)
    assert old['stages']==new['stages'] and old['journal_sha256']==new['journal_sha256']
    assert any(p[3]>0 for p in new['rank_rows']) and any(p[3]==0 for p in new['rank_rows'])


def test_actual_builder_output_attaches_and_matches_independent_serializer(native,tmp_path):
    import importlib.util
    from types import SimpleNamespace
    spec=importlib.util.spec_from_file_location('ordered_builder_under_test',ROOT/'experiments/ordered_rank/build.py')
    builder=importlib.util.module_from_spec(spec);spec.loader.exec_module(builder)
    helper=tmp_path/'builder.so';builder.compile_helper(helper)
    lib,_=native;live,data,n,path,_=fixture(native,tmp_path)
    output=tmp_path/'actual-builder.bin'
    options=SimpleNamespace(source=str(live/'base-tags.bin'),output=str(output),work_dir=str(tmp_path/'build-proof'),
                            field='seq',kind='int64',expected_dictionary_count=7,reserve_bytes=0,max_memory_bytes=4000000000,
                            max_output_bytes=1500000000,helper=str(helper),plan_only=False)
    result=builder.build(options);assert result['status']=='pass'
    assert output.read_bytes()==path.read_bytes()
    handle=lib.anchor_live_open(str(live).encode(),12345,n,8,2,1);assert handle
    try:
        assert lib.anchor_live_ordered_rank_configure(handle,str(output).encode(),1500000000)==0
        for key,ids in data.items():assert query(native,handle,[[key]])[0]==sorted(ids)
    finally:lib.anchor_live_close(handle)


@pytest.mark.parametrize('damage',['truncate','header'])
def test_changed_mapping_is_rejected_before_mapped_access(tmp_path,damage):
    import os,subprocess,sys
    code=r'''
import ctypes as C
from pathlib import Path
import sys
from test_ordered_rank_parallel import native,fixture,query
native=native.__wrapped__();lib,_=native
live,data,n,path,scalars=fixture(native,Path(sys.argv[1]))
handle=lib.anchor_live_open(str(live).encode(),12345,n,8,2,1);assert handle
try:
    assert lib.anchor_live_ordered_rank_configure(handle,str(path).encode(),1500000000)==0
    if sys.argv[2]=='truncate':
        with path.open('r+b') as out:out.truncate(0)
    else:
        # A corrupt dictionary_count would previously control binary search
        # before the identity check, potentially indexing outside the mapping.
        with path.open('r+b') as out:out.seek(8+7*8);out.write(bytes([255])*8);out.flush()
    assert query(native,handle,[['#ord:seq:int64:0:']])[0] is None
finally:lib.anchor_live_close(handle)
'''
    env=dict(os.environ,PYTHONPATH=os.pathsep.join(map(str,(ROOT/'scripts',ROOT/'tests'))))
    result=subprocess.run([sys.executable,'-c',code,str(tmp_path),damage],env=env,capture_output=True,text=True,timeout=30)
    assert result.returncode==0,result.stdout+result.stderr


def test_parallel_serial_exact_and_low_cardinality_bitsets(native,tmp_path):
    from fissiondb._anchor_ordered import compile as compile_where
    lib,roaring=native;live,data,n,path,_=fixture(native,tmp_path)
    handle=lib.anchor_live_open(str(live).encode(),12345,n,8,2,1);assert handle
    try:
        assert lib.anchor_live_ordered_rank_threads_get(handle)==-1
        assert lib.anchor_live_ordered_rank_configure(handle,str(path).encode(),1500000000)==0
        assert lib.anchor_live_ordered_rank_threads_get(handle)==1
        groups=[['category:quarter'],compile_where({'seq':-65},{'seq':'int64'})[0]]
        serial,first=query(native,handle,groups)
        assert first[52:56]==[1,1,1,3]
        assert lib.anchor_live_ordered_rank_threads_configure(handle,4)==0
        assert lib.anchor_live_ordered_rank_threads_get(handle)==4
        parallel,second=query(native,handle,groups)
        assert serial==parallel and second[52:56]==[1,4,4,3]
        for invalid in [0,-1,5,1000]:assert lib.anchor_live_ordered_rank_threads_configure(handle,invalid)==-1
        assert lib.anchor_live_ordered_rank_threads_get(handle)==4
        class RoaringStats(C.Structure):
            _fields_=[('v'+str(i),C.c_uint32) for i in range(12)]+[('sum',C.c_uint64),('cardinality',C.c_uint64)]
        roaring.roaring_bitmap_statistics.argtypes=[C.c_void_p,C.POINTER(RoaringStats)]
        flat=[k.encode() for group in groups for k in group];keys=(C.c_char_p*len(flat))(*flat);sizes=(C.c_int*2)(1,len(groups[1]))
        profile=(C.c_uint64*56)();assert lib.anchor_live_read_lock(handle)==0
        try:
            bitmap=lib.anchor_live_filter_profiled(handle,keys,sizes,2,profile);assert bitmap
            st=RoaringStats();roaring.roaring_bitmap_statistics(bitmap,C.byref(st));roaring.roaring_bitmap_free(bitmap)
            assert st.cardinality==len(serial) and st.v3==2 and st.v1<=1
            assert st.v6<8192  # Each of the two preserved bitsets has<4096 values.
        finally:lib.anchor_live_read_unlock(handle)
    finally:lib.anchor_live_close(handle)


def test_parallel_allocation_error_closes_native_query(residual,tmp_path):
    from test_frozen_filter_mask import run_code
    library=build_library('ordered-fault')
    assert library.exists()
    code=r'''
from test_ordered_rank_parallel import sidecar
from fissiondb._ordered_meta import key as sortable_key
prepare_metadata();source=root/'live/base-tags.bin';fp=struct.unpack_from('<Q',source.read_bytes(),24)[0]
values={int.from_bytes(sortable_key(START,'timestamp'),'big'):list(range(4500)),
        int.from_bytes(sortable_key(START+1,'timestamp'),'big'):list(range(4500,5120))}
sidecar(source,root/'rank.bin','published_at','timestamp',values,5120,fp)
attach=_lib.anchor_index_experimental_ordered_rank;attach.argtypes=[C.c_void_p,C.c_char_p,C.c_uint64];attach.restype=C.c_int
threads=_lib.anchor_index_experimental_ordered_rank_threads;threads.argtypes=[C.c_void_p,C.c_int];threads.restype=C.c_int
with AnchorIndex(**kwargs) as index:
    assert attach(index._handle,str(root/'rank.bin').encode(),1500000000)==0 and threads(index._handle,4)==0
    with index.context(nprobe=32,rerank=400,memory_bytes=64000000) as query:
        try:query.search(x[0],where=all_filter)
        except OSError:pass
        else:raise AssertionError('Expected injected allocationfailure')
        assert query._handle is None
    assert index.count==5120
(root/'result.json').write_text(json.dumps({'failed_closed':True}))
'''
    assert run_code(library,'mask',residual,tmp_path/'failure',code)=={'failed_closed':True}
