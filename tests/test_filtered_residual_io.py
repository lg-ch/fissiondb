"""Opt-in ID sidecar: exact results/candidates, CRUD, bounded ownership, integrity."""
import os
from pathlib import Path
import platform
import subprocess
import sys
import pytest
from test_anchor_residual import residual
ROOT=Path(__file__).resolve().parents[1]
@pytest.fixture(scope='module')
def sidecar_library(tmp_path_factory):
    out=tmp_path_factory.mktemp('filtered-io')/'library.so'
    source=Path(os.environ.get('FISSIONDB_SIDECAR_SOURCE_ROOT',ROOT))
    flags=['-march=armv8.2-a+dotprod+fp16'] if platform.machine()=='aarch64' else ['-march=x86-64']
    subprocess.run(['cc','-O2',*flags,'-fPIC','-shared','-std=c11','-fopenmp','-Wall','-Wextra','-Werror','-Wno-unused-parameter','-Wno-misleading-indentation','-DFISSIONDB_EXPERIMENTAL_FILTERED_RESIDUAL_IO','-DFISSIONDB_EXPERIMENTAL_FROZEN_FILTER_MASK',str(source/'src/anchor.c'),str(source/'src/anchor_live.c'),'-lm','-fopenmp','-luring','-lroaring','-lxxhash','-lpthread','-lcurl','-o',str(out)],check=True)
    return out
SETUP='''
import ctypes as C,json,struct,sys,shutil,numpy as np
from pathlib import Path
from fissiondb import AnchorIndex
from fissiondb._anchor_native import _lib
root,index,base,residual=map(Path,sys.argv[1:]);source=root/'source';shutil.copytree(residual,source)
x=np.memmap(base,dtype='<f2',mode='r',offset=8,shape=(5120,1024)).astype('f4')
build=_lib.anchor_index_experimental_build_ids;build.argtypes=[C.c_void_p,C.c_char_p];build.restype=C.c_int
enable=_lib.anchor_index_experimental_enable_ids;enable.argtypes=[C.c_void_p,C.c_char_p];enable.restype=C.c_int
select=_lib.anchor_query_experimental_filtered_ids;select.argtypes=[C.c_void_p,C.c_int];select.restype=C.c_int
signature=_lib.anchor_query_experimental_filtered_candidate_signature;signature.argtypes=[C.c_void_p,C.POINTER(C.c_uint64)];signature.restype=C.c_int
stats=_lib.anchor_query_experimental_filtered_ids_stats;stats.argtypes=[C.c_void_p,C.POINTER(C.c_uint64)];stats.restype=C.c_int
def counters(q):
 out=(C.c_uint64*11)();assert stats(q._handle,out)==0;return list(out)
def answer(q,**kw):
 ids,scores,s=q.search(x[23],**kw)
 value=(C.c_uint64*4)();assert signature(q._handle,value)==0
 return dict(ids=ids.tolist(),scores=scores.view('<u4').tolist(),entries=s['entries'],candidates=s.get('diagnostic'),native_signature=list(value))
sidecar=root/'ids.bin'
kwargs=dict(directory=index,base_path=base,residual_dir=source)
'''
def run(library,fixture,root,code):
    index,base,res,_=fixture
    env=dict(os.environ,PYTHONPATH=str(ROOT/'scripts'),FISSIONDB_ANCHOR_LIBRARY=str(library),OMP_NUM_THREADS='1',OPENBLAS_NUM_THREADS='1')
    r=subprocess.run([sys.executable,'-c',SETUP+code,str(root),str(index),str(base),str(res)],capture_output=True,text=True,env=env,timeout=180)
    assert r.returncode==0,r.stdout+r.stderr

def test_exact_page_selection_fallbacks_and_candidates(sidecar_library,residual,tmp_path):
 run(sidecar_library,residual,tmp_path,'''
with AnchorIndex(**kwargs) as idx:
 before=_lib.anchor_index_bytes(idx._handle)
 assert build(idx._handle,bytes(sidecar))==0
 assert build(idx._handle,bytes(sidecar))==-1
 assert enable(idx._handle,bytes(sidecar))==0
 assert _lib.anchor_index_bytes(idx._handle)>before
 with idx.context(nprobe=32,rerank=5120,memory_bytes=64*1024*1024) as q:
  assert enable(idx._handle,bytes(sidecar))==-1
  for width in [1,32,256]:
   q.residual_io(batch_cells=width,overlap=True,direct=True)
   for allowed in [[23]+list(range(10000,15000)),list(range(0,5120,71))+list(range(10000,15000)),list(range(5000))]:
    query=dict(allowed_ids=allowed,diagnostic_ids=[0,23,71,5100],diagnostic_unique=True)
    assert select(q._handle,0)==0;expected=answer(q,**query)
    assert select(q._handle,1)==0;got=answer(q,**query)
    assert got==expected,(width,allowed[:3],got,expected)
  s=counters(q);assert s[0]>0 and s[1]==9 and s[3]>0 and s[4]>0 and s[5]>0 and s[8]>0 and s[9]>0 and s[10]==0,s
  assert answer(q,allowed_ids=[23])['native_signature']==[0,0,0,0], 'small-filter signature must be cleared'
  assert select(q._handle,0)==0;expected=answer(q)
  assert select(q._handle,1)==0;assert answer(q)==expected;assert counters(q)[2]==1
  q.residual_io(batch_cells=32,overlap=False,direct=False)
  assert select(q._handle,0)==0;expected=answer(q,allowed_ids=list(range(5000)))
  assert select(q._handle,1)==0;assert answer(q,allowed_ids=list(range(5000)))==expected;assert counters(q)[2]==2
''')

def test_live_vector_metadata_delete_and_reopen(sidecar_library,residual,tmp_path):
 run(sidecar_library,residual,tmp_path,'''
kwargs['live_dir']=root/'live';kwargs['auto_pack_bytes']=0
with AnchorIndex(**kwargs) as idx:
 assert build(idx._handle,bytes(sidecar))==0
 assert enable(idx._handle,bytes(sidecar))==0
 idx.add_metadata(range(5000),{'kind':'keep'})
 idx.set_metadata(24,{'kind':'other'});idx.set_metadata(25,{'kind':'keep','secondary':'yes'})
 idx.update(23,-x[23],{'kind':'keep'});idx.delete(71)
 added=idx.insert(x[23],{'kind':'keep'});idx.pack_live()
 with idx.context(nprobe=32,rerank=5120,memory_bytes=64*1024*1024) as q:
  for kw in [dict(allowed_ids=list(range(5000))+[added]),dict(where={'kind':'keep'})]:
   assert select(q._handle,0)==0;a=answer(q,**kw)
   before=counters(q)[1]
   assert select(q._handle,1)==0;b=answer(q,**kw);assert a==b
   assert counters(q)[1]==before+1,'CRUD must exercise sidecar, not small-filter shortcut'
   assert 71 not in b['ids'] and added in b['ids']
  assert q.search(-x[23],where={'kind':'keep'})[0][0]==23
  assert q.search(x[25],where={'kind':'keep'})[0][0]==25
  assert 24 not in q.search(x[24],where={'kind':'keep'})[0]
with AnchorIndex(**kwargs) as idx:
 assert enable(idx._handle,bytes(sidecar))==0
 with idx.context(nprobe=32,rerank=5120,memory_bytes=64*1024*1024) as q:
  assert select(q._handle,1)==0;assert 71 not in answer(q,where={'kind':'keep'})['ids'];assert counters(q)[1]==1
''')

@pytest.mark.parametrize('corrupt',['header','hashes','id_page','source','after_open'])
def test_corruption_rejected(sidecar_library,residual,tmp_path,corrupt):
 run(sidecar_library,residual,tmp_path,'''\nkind='''+repr(corrupt)+'''
with AnchorIndex(**kwargs) as idx:
 assert build(idx._handle,bytes(sidecar))==0
 if kind=='after_open':assert enable(idx._handle,bytes(sidecar))==0
 target=source/'res512.bin' if kind=='source' else sidecar
 offset={'header':8,'hashes':sidecar.stat().st_size-1,'id_page':4096,'source':0,'after_open':4096}[kind]
 with target.open('r+b') as f:f.seek(offset);old=f.read(1);f.seek(offset);f.write(bytes([old[0]^1]))
 if kind in ('header','hashes','source'):assert enable(idx._handle,bytes(sidecar))==-1
 else:
  if kind=='id_page':assert enable(idx._handle,bytes(sidecar))==0
  with idx.context(nprobe=32,rerank=5120,memory_bytes=64*1024*1024) as q:
   assert select(q._handle,1)==0
   try:answer(q,allowed_ids=list(range(5120)))
   except OSError:pass
   else:raise AssertionError('corruption admitted')
''')


def test_budget_fallback_retains_exactness(sidecar_library,residual,tmp_path):
 run(sidecar_library,residual,tmp_path,'''
with AnchorIndex(**kwargs) as idx:
 assert build(idx._handle,bytes(sidecar))==0
 assert enable(idx._handle,bytes(sidecar))==0
 with idx.context(nprobe=32,rerank=5120,memory_bytes=16*1024*1024) as q:
  expected=answer(q,allowed_ids=list(range(5000)))
  assert select(q._handle,1)==0
  assert answer(q,allowed_ids=list(range(5000)))==expected
  assert counters(q)[2]==1 and counters(q)[0]==0,counters(q)
''')


def test_coalesced_reads_account_for_gaps_and_position_scratch(sidecar_library,residual,tmp_path):
 run(sidecar_library,residual,tmp_path,'''
allowed=list(range(0,5120,71))+list(range(10000,15000))
offsets=np.fromfile(index/'offs.bin',dtype='<u8')//132*72
records=np.fromfile(source/'res512.bin',dtype='u1').reshape(-1,72)
record_ids=np.ascontiguousarray(records[:,:4]).view('<u4').reshape(-1)
requests=read_pages=skipped=selected_pages=unmerged=0
for low,high in zip(offsets,offsets[1:]):
 low,high=int(low),int(high)
 count=(high-low)//72
 if not count:continue
 total=((high-low)+(low%4096)+4095)//4096
 pages=np.zeros(total,dtype=bool)
 for e,id in enumerate(record_ids[low//72:high//72]):
  if int(id)%71==0:
   start=(low%4096)+e*72;pages[start//4096]=pages[(start+71)//4096]=True
 selected=np.flatnonzero(pages).tolist();selected_pages+=len(selected)
 if not selected:skipped+=total;continue
 unmerged+=1+sum(b-a>1 for a,b in zip(selected,selected[1:]))
 # Independent union of selected-page runs, merge only gaps of at most4pages.
 begin=last=selected[0]
 for page in selected[1:]:
  if page-last-1>4:
   requests+=1;read_pages+=last-begin+1;begin=page
  last=page
 requests+=1;read_pages+=last-begin+1
 skipped+=total
skipped-=read_pages
assert requests<unmerged and read_pages>selected_pages,(requests,unmerged,read_pages,selected_pages)
with AnchorIndex(**kwargs) as idx:
 assert build(idx._handle,bytes(sidecar))==0
 assert enable(idx._handle,bytes(sidecar))==0
 with idx.context(nprobe=32,rerank=5120,memory_bytes=64*1024*1024) as q:
  q.residual_io(batch_cells=32,overlap=True,direct=True)
  expected=answer(q,allowed_ids=allowed,diagnostic_ids=[0,71,142],diagnostic_unique=True)
  assert select(q._handle,1)==0
  assert answer(q,allowed_ids=allowed,diagnostic_ids=[0,71,142],diagnostic_unique=True)==expected
  observed=counters(q)
  assert observed[6:10]==[requests,read_pages*4096,read_pages,skipped],(observed,[requests,read_pages,skipped])
  capacity=8*1024*1024
  id_capacity=((capacity//18+32*8192+4095)//4096)*4096
  position_bytes=(capacity//72)*4
  assert observed[0]==id_capacity+position_bytes+capacity//4096,observed
  # Disabling the optimization releases the one owned allocation, including
  # positions. Re-enabling and changing batch width must rebuild safe scratch.
  assert select(q._handle,0)==0 and counters(q)[0]==0
  q.residual_io(batch_cells=1,overlap=False,direct=True)
  assert select(q._handle,1)==0
  assert answer(q,allowed_ids=allowed,diagnostic_ids=[0,71,142],diagnostic_unique=True)==expected
''')


def test_span_threshold_and_cell_boundaries_exhaustively(tmp_path):
    import ctypes as C
    source=Path(os.environ.get('FISSIONDB_SIDECAR_SOURCE_ROOT',ROOT))
    program=tmp_path/'span.c'
    program.write_text('#include <stddef.h>\n#include <stdint.h>\n#include <sys/stat.h>\n'+
        '#include "'+str(source/'experiments/filtered_residual_io/types.h')+'"\n'+
        'size_t span(const uint8_t*p,size_t n,size_t first){return fr_selected_span_end(p,n,first);}\n')
    library=tmp_path/'span.so'
    subprocess.run(['cc','-O2','-fPIC','-shared','-std=c11','-Wall','-Wextra','-Werror',str(program),'-o',str(library)],check=True)
    native=C.CDLL(str(library));native.span.argtypes=[C.POINTER(C.c_uint8),C.c_size_t,C.c_size_t];native.span.restype=C.c_size_t
    for mask in range(1<<12):
        pages=[(mask>>i)&1 for i in range(12)]
        buf=(C.c_uint8*12)(*pages)
        # A supplied cell boundary may fall directly before a selected page.
        for end in (6,12):
            for first in range(end):
                if not pages[first]:continue
                selected=[i for i in range(first,end) if pages[i]]
                expected=first
                for position in selected[1:]:
                    if position-expected-1>4:break
                    expected=position
                assert native.span(buf,end,first)==expected+1,(mask,end,first)
