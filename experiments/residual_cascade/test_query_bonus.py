"""Compare the bonus query pipeline with its unchanged cascade baseline."""
import ctypes as C
import importlib.util
import os
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

HERE=Path(__file__).resolve().parent
SPEC=importlib.util.spec_from_file_location('cascade_base_test_fixtures',HERE/'test_cascade.py')
BASE=importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BASE)
RUN=BASE.MODULE


@pytest.fixture(scope='module')
def built(tmp_path_factory):
    # Reuse the existing small engine fixture, compiling only the tested256bit
    # variant rather than all four formats for this pipeline-specific suite.
    library_path=tmp_path_factory.mktemp('cascade-bonus-query-library')/'cascade256.so'
    RUN.compile(library_path,256)
    library=RUN.library(library_path,256)
    library.rc_query_bonus.argtypes=[C.c_void_p,C.c_void_p]+[C.c_uint32]*4+[C.c_void_p,C.c_void_p,C.POINTER(RUN.Stats)]
    library.rc_query_bonus.restype=C.c_int
    return BASE.built.__wrapped__(SimpleNamespace(param=256),tmp_path_factory,
                                  {256:(library_path,library)})


def search(lib,handle,q,pool,reservoir=None):
    ids=np.empty(10,np.uint32);scores=np.empty(10,np.float32);stats=RUN.Stats()
    if reservoir is None:
        n=lib.rc_query(handle,q.ctypes.data,256,pool,64,ids.ctypes.data,scores.ctypes.data,C.byref(stats))
    else:
        n=lib.rc_query_bonus(handle,q.ctypes.data,256,pool,reservoir,64,
                             ids.ctypes.data,scores.ctypes.data,C.byref(stats))
    return n,ids,scores,stats


def open_case(built,mode,early=1):
    p,lib,before,_=built
    handle=lib.rc_open(os.fsencode(p/'cascade'),os.fsencode(p/'source/live/live.log'))
    assert handle
    assert lib.rc_configure_io(handle,mode,16,0,early)==0
    return p,lib,handle,before


@pytest.mark.parametrize('mode',[0,1,2],ids=['baseline-io','coalesce','pipeline'])
def test_equal_reservoir_preserves_results_and_reads(built,mode):
    p,lib,h,before=open_case(built,mode)
    try:
        for q in np.load(p/'queries.npy'):
            a,ids_a,scores_a,sa=search(lib,h,q,128)
            b,ids_b,scores_b,sb=search(lib,h,q,128,128)
            assert a==b==10
            np.testing.assert_array_equal(ids_a,ids_b)
            np.testing.assert_array_equal(scores_a,scores_b)
            for name in ('stage1_reads','stage1_bytes','stage1_scored',
                         'stage2_reads','stage2_bytes','stage2_scored',
                         'rerank_reads','rerank_bytes'):
                assert getattr(sa,name)==getattr(sb,name)
    finally:lib.rc_close(h)
    assert BASE.source_hashes(p/'source')==before


@pytest.mark.parametrize('mode',[0,1,2],ids=['baseline-io','coalesce','pipeline'])
def test_larger_reservoir_adds_candidates_without_extra_suffix_reads(built,mode):
    p,lib,h,before=open_case(built,mode)
    expanded=False
    try:
        for q in np.load(p/'queries.npy')[:8]:
            a,_,_,sa=search(lib,h,q,128)
            b,_,_,sb=search(lib,h,q,128,2048)
            assert a==b==10
            assert sa.stage1_reads==sb.stage1_reads
            assert sa.stage1_bytes==sb.stage1_bytes
            assert sa.stage1_scored==sb.stage1_scored
            assert sa.stage2_reads==sb.stage2_reads
            assert sa.stage2_bytes==sb.stage2_bytes
            assert sa.stage2_scored<=sb.stage2_scored<=128+2048
            assert sa.rerank_reads==sb.rerank_reads==64
            expanded |= sb.stage2_scored>sa.stage2_scored
        assert expanded
    finally:lib.rc_close(h)
    assert BASE.source_hashes(p/'source')==before


def test_bonus_full_pool_and_reject_modes(built):
    p,lib,h,_=open_case(built,2,early=0)
    q=np.load(p/'queries.npy')[0]
    try:
        a,ids_a,scores_a,sa=search(lib,h,q,8192)
        b,ids_b,scores_b,sb=search(lib,h,q,8192,8192)
        assert a==b==10 and sa.stage2_scored==sb.stage2_scored==4096
        np.testing.assert_array_equal(ids_a,ids_b)
        np.testing.assert_array_equal(scores_a,scores_b)
        small=search(lib,h,q,128,2048)
        assert lib.rc_configure_io(h,2,16,0,1)==0
        early=search(lib,h,q,128,2048)
        np.testing.assert_array_equal(small[1],early[1]);np.testing.assert_array_equal(small[2],early[2])
        assert search(lib,h,q,128,127)[0]==-1
        assert search(lib,h,q,500000,500001)[0]==-1
    finally:lib.rc_close(h)
