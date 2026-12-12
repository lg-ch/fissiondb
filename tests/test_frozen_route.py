"""Opt-in frozen global routing: scores, candidates, tokens and exact union.

Run with a private FISSIONDB_EXPERIMENTAL_GLOBAL_ROUTE native build. No live
case is accepted; standard AnchorSearchGroup remains the live product path.
"""
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
import os
import shutil
import struct
import subprocess

import numpy as np
import pytest
from fissiondb import AnchorIndex
from fissiondb.anchors import _lib
from fissiondb.frozen_route import FrozenGlobalSearch
from fissiondb.mapping import IndexMapping

pytestmark=pytest.mark.skipif(not hasattr(_lib,'anchor_query_route_frozen'),
                            reason='requires experimental global-route native build')
ROOT=Path(__file__).resolve().parents[1]


@pytest.fixture(scope='module')
def frozen(tmp_path_factory):
    root=tmp_path_factory.mktemp('global-route')
    rng=np.random.default_rng(90721)
    vectors=rng.normal(size=(8192,64)).astype('f4')
    vectors/=np.linalg.norm(vectors,axis=1,keepdims=True)
    queries=rng.normal(size=(8,64)).astype('f4')
    paths={}
    for parts in (1,2):
        paths[parts]=[]
        for i in range(parts):
            path=root/f'p{parts}-{i}';path.mkdir()
            base=path/'base.f16bin';part=vectors[i*(8192//parts):(i+1)*(8192//parts)].astype('f2')
            base.write_bytes(struct.pack('<II',*part.shape)+part.tobytes())
            index=path/'index';index.mkdir()
            subprocess.run([str(ROOT/'fissiondb-engine'),'abuild',str(base),str(index),str(64//parts),
                '--m','2','--eps','999','--tqbits','4','--seed','52'],check=True,capture_output=True,
                env={**os.environ,'OMP_NUM_THREADS':'1'})
            with AnchorIndex(index,base) as native:native.build_residual(path/'residual')
            paths[parts].append((index,base,path/'residual'))
    return vectors,queries,paths


@pytest.mark.parametrize('int8',[False,True])
def test_route_scores_and_ids_match_normalized_reference(frozen,int8):
    _,queries,paths=frozen
    index,base,_=paths[1][0]
    anchors=np.fromfile(index/'anchors.bin',dtype='f4').reshape(-1,64)
    if int8:
        anchors=np.rint(anchors*(np.float32(127)/(np.max(np.abs(anchors))+np.float32(1e-9)))).astype('i1').astype('f8')
    anchors=anchors.astype('f8')/np.linalg.norm(anchors.astype('f8'),axis=1,keepdims=True)
    with AnchorIndex(index,base,int8=int8) as idx,idx.context(nprobe=16,rerank=400) as query:
        for vector in queries:
            plan=query.route_frozen(vector)
            scores=anchors@(vector.astype('f8')/np.linalg.norm(vector.astype('f8')))
            expected=np.lexsort((np.arange(len(scores)),-scores))[:16]
            assert plan.cells==tuple(expected)
            np.testing.assert_allclose(plan.scores,scores[expected],atol=2e-6)
            assert all(-1<=s<=1 for s in plan.scores)


def test_plan_tokens_are_single_use_context_and_query_bound(frozen):
    _,queries,paths=frozen;index,base,_=paths[1][0]
    with AnchorIndex(index,base) as idx,idx.context(nprobe=16,rerank=400) as query,idx.context(nprobe=16,rerank=400) as other:
        plan=query.route_frozen(queries[0])
        with pytest.raises(ValueError,match='another query context'):other.search_routed(plan,plan.cells)
        with pytest.raises(ValueError,match='unique members'):query.search_routed(plan,[plan.cells[0]]*2)
        changed=replace(plan,vector=tuple(map(float,queries[1])))
        with pytest.raises(ValueError,match='different query'):query.search_routed(changed,plan.cells)
        query.search_routed(plan,plan.cells)
        with pytest.raises(ValueError,match='consumed'):query.search_routed(plan,plan.cells)
        plan=query.route_frozen(queries[0]);query.route_frozen(queries[1])
        with pytest.raises(ValueError,match='stale'):query.search_routed(plan,plan.cells)
        plan=query.route_frozen(queries[0]);query.search(queries[0])
        with pytest.raises(ValueError,match='stale'):query.search_routed(plan,plan.cells)
        plan=query.route_frozen(queries[0]);query.close()
        with pytest.raises(RuntimeError,match='closed'):query.search_routed(plan,plan.cells)


def test_equal_representative_scores_keep_lowest_cell_ids(frozen,tmp_path):
    _,queries,paths=frozen;index,base,_=paths[1][0]
    copied=tmp_path/'ties';shutil.copytree(index,copied)
    anchors=np.fromfile(copied/'anchors.bin',dtype='f4').reshape(-1,64)
    anchors[:]=anchors[0];anchors.tofile(copied/'anchors.bin')
    with AnchorIndex(copied,base) as idx,idx.context(nprobe=16,rerank=400) as query:
        assert query.route_frozen(queries[0]).cells==tuple(range(16))


@pytest.mark.parametrize('compressed',[False,True])
def test_full_global_budget_equals_exact_union_and_monolith(frozen,compressed):
    vectors,queries,paths=frozen
    mapping=IndexMapping(64,'frozen-route-test-v1')
    unit=vectors.astype('f2').astype('f8');unit/=np.linalg.norm(unit,axis=1,keepdims=True)
    with ExitStack() as stack:
        indexes={}
        for i,(index,base,residual) in enumerate(paths[2]):
            indexes[f'p{i}']=stack.enter_context(AnchorIndex(index,base,**({'residual_dir':residual} if compressed else {})))
        group=stack.enter_context(FrozenGlobalSearch(indexes,global_probes=64,
            mappings={n:mapping for n in indexes},workers=2,rerank=8192))
        index,base,residual=paths[1][0]
        mono=stack.enter_context(AnchorIndex(index,base,**({'residual_dir':residual} if compressed else {})))
        monoquery=stack.enter_context(mono.context(nprobe=64,rerank=8192))
        for vector in queries:
            result=group.search(vector,top_k=10)
            ids=[h['id']+int(h['index'][1:])*4096 for h in result['hits']]
            reference=np.lexsort((np.arange(len(unit)),-(unit@vector)))[:10]
            assert ids==list(reference)
            mid,mscores,_=monoquery.search(vector)
            assert ids==list(mid)
            np.testing.assert_allclose([h['score'] for h in result['hits']],mscores,atol=2e-6)
            assert result['budget']['probes']==64
        allowed={'p0':list(range(0,4096,2)),'p1':list(range(0,4096,2))}
        result=group.search(queries[0],allowed_ids=allowed)
        assert all(h['id']%2==0 for h in result['hits'])


def test_global_budget_is_selected_by_union_of_scores(frozen):
    _,queries,paths=frozen;mapping=IndexMapping(64,'frozen-route-test-v1')
    with ExitStack() as stack:
        indexes={f'p{i}':stack.enter_context(AnchorIndex(index,base)) for i,(index,base,_) in enumerate(paths[2])}
        group=stack.enter_context(FrozenGlobalSearch(indexes,global_probes=13,
            mappings={n:mapping for n in indexes},workers=2,rerank=400))
        expected=[]
        for name,index in indexes.items():
            with index.context(nprobe=13,rerank=400) as query:
                plan=query.route_frozen(queries[0])
                expected.extend((-s,name,c) for c,s in zip(plan.cells,plan.scores))
        result=group.search(queries[0]);selected={d['index']:d['selected_cells'] for d in result['stats']}
        assert {(name,c) for _,name,c in sorted(expected)[:13]}=={(name,c) for name,cells in selected.items() for c in cells}
        assert sum(map(len,selected.values()))==13
        assert result['experimental'] and result['budget']['rerank_scope']=='per_index'


def test_live_handles_are_refused_and_zero_cell_plan_is_explicit(frozen,tmp_path):
    _,queries,paths=frozen;index,base,_=paths[1][0]
    with AnchorIndex(index,base,live_dir=tmp_path/'live') as live:
        with pytest.raises(ValueError,match='live/fission'):FrozenGlobalSearch({'live':live},global_probes=8)
        with live.context(nprobe=8,rerank=32) as query:
            with pytest.raises(ValueError,match='live/fission'):query.route_frozen(queries[0])
    with AnchorIndex(index,base) as idx,idx.context(nprobe=8,rerank=32) as query:
        plan=query.route_frozen(queries[0]);ids,_,stats=query.search_routed(plan,[])
        assert len(ids)==0 and stats['probes']==0
