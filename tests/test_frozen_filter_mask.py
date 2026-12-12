"""Exact optional frozen eligibility mask, using small generated fixtures only.

Both native variants come from the same current source. Each runs in a fresh
process with its own overlay; IDs, score bits, snapshots and journal are compared
without allowing module-global native-library reuse to hide the tested variant.
"""
import json
import os
from pathlib import Path
import platform
import subprocess
import sys

import pytest

from test_anchor_residual import residual

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope='module')
def filter_libraries(tmp_path_factory):
    root = tmp_path_factory.mktemp('frozen-filter-library')
    flags = ['-march=armv8.2-a+dotprod+fp16'] if platform.machine() == 'aarch64' else ['-march=x86-64']
    libraries = {}
    for mode in ('baseline', 'mask'):
        path = root / (mode + '.so')
        experimental = ['-DFISSIONDB_EXPERIMENTAL_FROZEN_FILTER_MASK'] if mode == 'mask' else []
        subprocess.run(['cc', '-O2', *flags, '-fPIC', '-shared', '-std=c11', '-fopenmp',
                        '-Wall', '-Wextra', '-Werror', '-Wno-unused-parameter',
                        '-Wno-misleading-indentation', *experimental,
                        str(ROOT/'src/anchor.c'), str(ROOT/'src/anchor_live.c'),
                        '-lm', '-fopenmp', '-luring', '-lroaring', '-lxxhash', '-lpthread', '-lcurl',
                        '-o', str(path)], check=True)
        libraries[mode] = path
    return libraries


SETUP = '''
import contextlib,ctypes as C,hashlib,json,shutil,struct,sys,numpy as np
from pathlib import Path
from fissiondb import AnchorIndex
from fissiondb._anchor_native import _lib
from test_fission_base_tags_delivery import write_base_tags,SCHEMA,START,_tags
root,index_path,base_path,residual_path=map(Path,sys.argv[1:5])
mode=sys.argv[5]
root.mkdir()
x=np.memmap(base_path,dtype='<f2',mode='r',offset=8,shape=(5120,1024)).astype('f4')
stats_fn=getattr(_lib,'anchor_query_experimental_frozen_filter_stats',None)
assert bool(stats_fn)==(mode=='mask')
if stats_fn:
    stats_fn.argtypes=[C.c_void_p,C.POINTER(C.c_uint64)];stats_fn.restype=C.c_int
def stats(query):
    if not stats_fn:return None
    out=(C.c_uint64*9)();assert stats_fn(query._handle,out)==0;return list(out)
def answer(query,q,diagnostic=False,**kw):
    if diagnostic:kw.update(diagnostic_ids=list(range(63))+[5119],diagnostic_unique=True)
    ids,scores,s=query.search(q,**kw)
    return dict(ids=ids.tolist(),score_bits=scores.view('<u4').tolist(),
                snapshot=s['snapshot'],entries=s['entries'],bytes=s['bytes'],
                candidates=s.get('diagnostic'))
kwargs=dict(directory=index_path,base_path=base_path,residual_dir=residual_path,
            live_dir=root/'live',auto_pack_bytes=0,
            fission_cell_capacity=64,fission_max_cells=128)
def metadata(bucket='a',date=START):
    return {'category':'all','bucket':bucket,'published_at':date}
def prepare_metadata():
    with AnchorIndex(**kwargs,ordered_fields=SCHEMA) as idx:assert idx.count==5120
    header=(root/'live/live.log').read_bytes();fingerprint=struct.unpack_from('<Q',header,16)[0]
    postings={}
    for i in range(5120):
        for key in _tags(metadata('a' if i<4500 else 'b',START+int(i>=4500)),{},SCHEMA):
            postings.setdefault(key,[]).append(i)
    write_base_tags(root/'live/base-tags.bin',postings,5120,fingerprint)
all_filter={'category':'all','published_at':{'gte':START,'lt':START+2}}
a_filter={'category':'all','bucket':'a','published_at':{'gte':START,'lt':START+1}}
'''


def run_code(library, mode, fixture, root, code):
    index, base, residual_dir, _ = fixture
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, (ROOT/'scripts', ROOT/'tests'))),
               FISSIONDB_ANCHOR_LIBRARY=str(library), OPENBLAS_NUM_THREADS='1',
               OMP_NUM_THREADS='1', FISSIONDB_INGEST_THREADS='1')
    result = subprocess.run([sys.executable, '-c', SETUP+code,
                             str(root), str(index), str(base), str(residual_dir), mode],
                            capture_output=True, text=True, env=env, timeout=180)
    assert result.returncode == 0, result.stdout+result.stderr
    return json.loads((root/'result.json').read_text())


def test_filters_crud_snapshot_and_reopen_exactly_match(filter_libraries, residual, tmp_path):
    code = '''
prepare_metadata();source=root/'live/base-tags.bin';source_hash=hashlib.sha256(source.read_bytes()).hexdigest()
result={'stages':{},'mask_stats':{}}
def queries(idx,name,changed,existing=None):
    with (contextlib.nullcontext(existing) if existing else
          idx.context(nprobe=32,rerank=5120,memory_bytes=64*1024*1024)) as q:
        # Alternate large, empty, small and unfiltered predicates on one context.
        # Metadata-only base ID 1 must remain in frozen eligibility after update.
        rows={};initial_stats=stats(q)
        rows['all']=answer(q,x[1],where=all_filter)
        assert rows['all']['ids'][0]==1
        assert rows['all']['snapshot']['filter_cardinality']==(5126 if changed else 5120)
        selected=stats(q)
        if selected:
            assert selected[0]==640 and selected[1]==initial_stats[1]+1 and selected[4]>0
            assert selected[7]==(5118 if changed else 5120)
        rows['category_date']=answer(q,x[4],where=a_filter)
        assert rows['category_date']['snapshot']['filter_cardinality']==(4504 if changed else 4500)
        before=stats(q)
        rows['empty_where']=answer(q,x[0],where={'bucket':'missing'})
        rows['empty_allowed']=answer(q,x[0],allowed_ids=[])
        rows['small']=answer(q,-x[2],allowed_ids=[2,3,5120] if changed else [2,3])
        assert rows['empty_where']['ids']==rows['empty_allowed']['ids']==[]
        after=stats(q)
        if after:assert after[1]==before[1] and after[7]==0
        rows['unfiltered']=answer(q,x[4])
        assert rows['unfiltered']['snapshot']['filter_cardinality'] is None
        rows['large_allowed']=answer(q,x[4],allowed_ids=list(range(4500))+list(range(5120,5128)))
        rows['intersection']=answer(q,x[4],where=a_filter,allowed_ids=list(range(4500))+list(range(5120,5128)))
        rows['all_again']=answer(q,x[1],where=all_filter)
        assert rows['all_again']==rows['all']
        if changed:
            rows['vector_replacement']=answer(q,-x[2],where=all_filter)
            rows['live_vector']=answer(q,-x[4090],where=all_filter)
            rows['live_replacement']=answer(q,-x[4099],where=all_filter)
            rows['live_deleted']=answer(q,-x[4092],where=all_filter)
            rows['deleted']=answer(q,x[3],where=all_filter)
            assert rows['vector_replacement']['ids'][0]==2
            assert rows['live_vector']['ids'][0]==5120
            assert rows['live_replacement']['ids'][0]==5121
            assert 5122 not in rows['live_deleted']['ids']
            assert 3 not in rows['deleted']['ids']
        result['stages'][name]=rows;result['mask_stats'][name]=stats(q)
with AnchorIndex(**kwargs) as idx:
    persistent=idx.context(nprobe=32,rerank=5120,memory_bytes=64*1024*1024)
    queries(idx,'initial',False,persistent)
    idx.set_metadata(1,metadata('b',START+1))
    idx.update(2,-x[2],metadata())
    idx.delete(3);idx.delete(3)
    try:idx.update(3,x[3],metadata())
    except OSError:pass
    else:raise AssertionError('deleted ID unexpectedly revived')
    for i in range(8):assert idx.insert(-x[4090+i],metadata())==5120+i
    idx.update(5121,-x[4099],metadata('b',START+1))
    idx.delete(5122)
    idx.flush_fission()
    queries(idx,'changed',True,persistent)
    persistent.close()
with AnchorIndex(**kwargs) as idx:queries(idx,'reopened',True)
assert result['stages']['changed']==result['stages']['reopened']
assert hashlib.sha256(source.read_bytes()).hexdigest()==source_hash
result['journal_sha256']=hashlib.sha256((root/'live/live.log').read_bytes()).hexdigest()
(root/'result.json').write_text(json.dumps(result))
'''
    results = {mode: run_code(lib, mode, residual, tmp_path/mode, code)
               for mode, lib in filter_libraries.items()}
    assert results['baseline']['stages'] == results['mask']['stages']
    assert results['baseline']['journal_sha256'] == results['mask']['journal_sha256']
    for counters in results['mask']['mask_stats'].values():
        assert counters[0] == counters[8] == 640
        assert counters[1] >= 5 and counters[2] == 0 and counters[3] >= 1
        assert counters[4] > 0 and counters[5] > 0 and counters[6] > 0


def test_budget_declines_mask_without_failing_query(filter_libraries, residual, tmp_path):
    code = '''
prepare_metadata()
with AnchorIndex(**kwargs) as idx:
    with idx.context(nprobe=32,rerank=400,memory_bytes=8*1024*1024) as q:
        result=answer(q,x[10],where=all_filter)
        result['mask_stats']=stats(q)
(root/'result.json').write_text(json.dumps(result))
'''
    results = {mode: run_code(lib, mode, residual, tmp_path/mode, code)
               for mode, lib in filter_libraries.items()}
    baseline = results['baseline']; mask = results['mask']
    baseline.pop('mask_stats'); counters = mask.pop('mask_stats')
    assert baseline == mask
    assert counters[0] == counters[1] == counters[4] == 0
    assert counters[2] == 1 and counters[5] > 0 and counters[8] == 640


def test_invalid_frozen_id_is_rejected_before_bitset_lookup(filter_libraries, residual, tmp_path):
    code = '''
corrupt=root/'corrupt';shutil.copytree(residual_path,corrupt)
with (corrupt/'res512.bin').open('r+b') as f:f.write(struct.pack('<I',2**32-1))
with AnchorIndex(index_path,base_path,residual_dir=corrupt) as idx:
    with idx.context(nprobe=32,rerank=5120,memory_bytes=64*1024*1024) as q:
        try:q.search(x[0],allowed_ids=list(range(5000)))
        except OSError:pass
        else:raise AssertionError('corrupt frozen ID was accepted')
        assert q._handle is None
(root/'result.json').write_text(json.dumps({'rejected':True}))
'''
    for mode, lib in filter_libraries.items():
        assert run_code(lib, mode, residual, tmp_path/mode, code) == {'rejected': True}


def test_frozen_candidate_pool_and_diagnostics_match(filter_libraries, residual, tmp_path):
    code = '''
with AnchorIndex(index_path,base_path,residual_dir=residual_path) as idx:
    with idx.context(nprobe=32,rerank=400,memory_bytes=64*1024*1024) as q:
        # Return the entire reranked candidate pool. Native diagnostics are
        # intentionally limited to an index without a live overlay.
        result={}
        for n in (4500,5000):
            result[str(n)]=answer(q,x[4501],allowed_ids=list(range(n)),
                                 top_k=400,diagnostic=True)
        result['unfiltered']=answer(q,x[4501],top_k=400,diagnostic=True)
        if stats_fn:assert stats(q)[1]==2 and stats(q)[3]==1
(root/'result.json').write_text(json.dumps(result))
'''
    results = {mode: run_code(lib, mode, residual, tmp_path/mode, code)
               for mode, lib in filter_libraries.items()}
    assert results['baseline'] == results['mask']


def test_filter_profile_resets_and_bulk_override_counts(filter_libraries, residual, tmp_path):
    code = '''
prepare_metadata()
fn=_lib.anchor_query_experimental_filter_profile
fn.argtypes=[C.c_void_p,C.POINTER(C.c_uint64)];fn.restype=C.c_int
def profile(query):
    out=(C.c_uint64*20)();assert fn(query._handle,out)==0;return list(out)
with AnchorIndex(**kwargs) as idx:
    with idx.context(nprobe=32,rerank=400,memory_bytes=64*1024*1024) as q:
        out=(C.c_uint64*20)(*([123]*20));assert fn(q._handle,out)==-1
        assert list(out)==[123]*20
        answer(q,x[1],where=all_filter)
        p=profile(q)
        assert p[0]==1 and p[1]>0 and p[2]>=p[3]>0 and p[4]>0
        assert p[15]>0 and p[17]==5120 and p[18]==0 and p[19]==1
        idx.set_metadata(1,metadata('b',START+1))
        idx.update(2,-x[2],metadata())
        idx.delete(3)
        answer(q,x[1],where=all_filter)
        p=profile(q)
        assert p[17]==5119 and p[18]==1 and stats(q)[7]==5118
        from concurrent.futures import ThreadPoolExecutor
        with idx.context(nprobe=32,rerank=400,memory_bytes=64*1024*1024) as q2:
            with ThreadPoolExecutor(max_workers=2) as pool:
                for _ in range(4):
                    a=pool.submit(answer,q,x[1],where=all_filter)
                    b=pool.submit(answer,q2,x[1],where=a_filter)
                    a.result();b.result()
                    assert profile(q)[17]==5119 and profile(q2)[17]==4498
                    assert profile(q)[18]==profile(q2)[18]==1
        assert _lib.anchor_query_search_filtered(q._handle,None,0,None,-1,None,None,0,None,None,None)==-1
        out=(C.c_uint64*20)(*([789]*20));assert fn(q._handle,out)==-1
        assert list(out)==[789]*20
        answer(q,x[1])
        p=profile(q)
        assert p==[1]+[0]*19
        out=(C.c_uint64*20)(*([456]*20));assert fn(None,out)==-1
        assert list(out)==[456]*20
(root/'result.json').write_text(json.dumps({'profile':'pass'}))
'''
    assert run_code(filter_libraries['mask'], 'mask', residual, tmp_path/'profile', code) == {'profile':'pass'}
