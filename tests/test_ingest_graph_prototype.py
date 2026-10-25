"""Independent correctness contracts for the experimental representative graph."""
import concurrent.futures
import importlib.util
from pathlib import Path
import numpy as np
import pytest

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('ingest_router',ROOT/'experiments/ingest_graph/router.py')
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)

@pytest.fixture(scope='module')
def library(tmp_path_factory):return module.compile_library(tmp_path_factory.mktemp('graph')/'router.so')

def data(n,d,seed=731):
    x=np.random.default_rng(seed).integers(-127,128,(n,d),dtype=np.int8)
    scales=(1/np.linalg.norm(x.astype(np.float64),axis=1)).astype(np.float32)
    return x,scales

@pytest.mark.parametrize('d',[1,63,128,768,1024])
def test_exhaustive_graph_search_and_scores(library,d):
    x,s=data(180,d)
    with module.Router(x,s,library=library,degree=8,build_ef=64) as g:
        g.add(len(x))
        for q in data(7,d,948)[0]:
            scores=(x.astype(np.int32)@q.astype(np.int32)).astype(np.float32)*s
            expected=np.lexsort((np.arange(len(x)),-scores))[:2]
            a,sa,_=g.search(q);b,sb,_=g.search(q,ef=len(x))
            np.testing.assert_array_equal(a,expected);np.testing.assert_array_equal(b,expected)
            np.testing.assert_array_equal(sa,scores[expected]);np.testing.assert_array_equal(sb,sa)


def test_incremental_add_repair_and_separate_reader_scratch(library):
    x,s=data(700,128)
    with module.Router(x,s,library=library,degree=16,build_ef=96) as g:
        for n in [128,256,700]:
            g.add(n)
            for q in x[[0,n-1]]:
                got,_,_=g.search(q,ef=n);want,_,_=g.search(q)
                np.testing.assert_array_equal(got,want)
        # Mutate representatives in place to model parent movement and repair.
        replacement,scale=data(100,128,919)
        g.vectors[:100]=replacement;g.scales[:100]=scale;g.repair(range(100))
        def run(i):
            w=g.lib.fission_route_work_create(g._handle)
            try:return g.search(g.vectors[i],ef=700,work=w)[:2]
            finally:g.lib.fission_route_work_free(w)
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            for i,(got,score) in zip(range(12),pool.map(run,range(12))):
                want,expected,_=g.search(g.vectors[i]);np.testing.assert_array_equal(got,want);np.testing.assert_array_equal(score,expected)
        mem=g.memory;assert mem['graph_bytes']<700*100 and mem['query_scratch_bytes']>=700*20


def test_duplicates_ties_and_invalid_arguments(library):
    x=np.ones((100,64),np.int8);s=np.full(100,1/8,np.float32)
    with module.Router(x,s,library=library,degree=8,build_ef=32) as g:
        g.add(100)
        for ef in [2,32,100]:np.testing.assert_array_equal(g.search(x[0],ef)[0],[0,1])
        with pytest.raises(ValueError):g.add(99)
        with pytest.raises(ValueError):g.search(x[0],1)
        with pytest.raises(ValueError):g.search(np.ones(128,np.int8),32)
        with pytest.raises(ValueError):g.repair([100])


def test_second_distribution_is_reachable_after_incremental_add(library):
    x,s=data(1200,64,194)
    x[:,1:]=(x[:,1:].astype(np.int16)//24).astype(np.int8)
    x[:600,0]=120;x[600:,0]=-120
    s=(1/np.linalg.norm(x.astype(np.float64),axis=1)).astype(np.float32)
    with module.Router(x,s,library=library,degree=16,build_ef=128) as g:
        g.add(600);g.add(1200)
        for i in range(900,920):
            got,_,_=g.search(x[i],128);assert got[0]==i
            exact,score,_=g.search(x[i]);complete,observed,_=g.search(x[i],1200)
            np.testing.assert_array_equal(complete,exact);np.testing.assert_array_equal(observed,score)
