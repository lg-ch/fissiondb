"""Experimental frozen-only global routing; requires its explicit native build.

This changes candidate allocation, not the geometry of independently built
indexes. It does not claim ANN equivalence to a physically rebuilt monolith.
Live/fission handles are refused so a live delta cannot be silently omitted.
"""
from contextlib import ExitStack
from concurrent.futures import wait
import ctypes as C
from dataclasses import dataclass
import hashlib
import operator
import time
import weakref

import numpy as np
from .anchors import _lib, _vector, _Stats
from .anchor_group import AnchorSearchGroup, ShardSearchError, _integer


def _bindings():
    route = getattr(_lib, 'anchor_query_route_frozen', None)
    routed = getattr(_lib, 'anchor_query_search_routed', None)
    if route is None or routed is None:
        raise RuntimeError('Build with FISSIONDB_EXPERIMENTAL_GLOBAL_ROUTE to enable frozen global routing')
    route.argtypes=[C.c_void_p,C.POINTER(C.c_float),C.c_int,C.POINTER(C.c_uint32),
                    C.POINTER(C.c_float),C.POINTER(C.c_uint64)]
    route.restype=C.c_int
    routed.argtypes=[C.c_void_p,C.POINTER(C.c_float),C.c_uint64,C.POINTER(C.c_uint32),
        C.c_int,C.c_int,C.POINTER(C.c_uint32),C.c_int,C.POINTER(C.c_uint32),
        C.POINTER(C.c_float),C.POINTER(_Stats)]
    routed.restype=C.c_int
    return route,routed


@dataclass(frozen=True)
class FrozenRoutePlan:
    owner: object
    token: int
    vector: tuple
    cells: tuple
    scores: tuple
    query_sha256: str
    route_ms: float


def route_frozen(query, vector, *, limit=None):
    route,_=_bindings()
    if query.index.live:
        raise ValueError('Frozen routing refuses every live/fission handle; live data needs a separate budget')
    vector=_vector(vector,query.index.dim)
    limit=_integer(query.nprobe if limit is None else limit,1,min(4096,query.nprobe),'route limit')
    ids=np.empty(limit,dtype='u4');scores=np.empty(limit,dtype='f4');token=C.c_uint64()
    began=time.perf_counter()
    with query._lock:
        if not query._handle:
            raise RuntimeError('Query context is closed')
        n=route(query._handle,vector.ctypes.data_as(C.POINTER(C.c_float)),limit,
            ids.ctypes.data_as(C.POINTER(C.c_uint32)),scores.ctypes.data_as(C.POINTER(C.c_float)),C.byref(token))
        if n == -3:
            raise ValueError('Frozen routing requires a local single-thread context without adaptive budgets or live storage')
        if n == -2:
            raise MemoryError('Frozen routing allocation exceeds native memory budget')
        if n < 0:
            raise ValueError('Invalid frozen route input or representative')
    return FrozenRoutePlan(weakref.ref(query),int(token.value),tuple(map(float,vector)),
        tuple(map(int,ids[:n])),tuple(map(float,scores[:n])),
        hashlib.sha256(vector.tobytes()).hexdigest(),(time.perf_counter()-began)*1000)


def validate_plan(query,plan,cells):
    if not isinstance(plan,FrozenRoutePlan) or plan.owner() is not query:
        raise ValueError('Route plan belongs to another query context')
    if not query._handle:
        raise RuntimeError('Query context is closed')
    if not isinstance(cells,(tuple,list,np.ndarray)):
        raise ValueError('Selected cells must be an explicit sequence')
    values=tuple(operator.index(i) for i in cells)
    if len(set(values))!=len(values) or not set(values)<=set(plan.cells):
        raise ValueError('Selected cells must be unique members of the route plan')
    return values


def invoke_routed(query,plan,cells,vector,top_k,allowed,ids,scores,stats):
    _,routed=_bindings()
    values=validate_plan(query,plan,cells)
    selected=np.asarray(values,dtype='u4')
    n=routed(query._handle,vector.ctypes.data_as(C.POINTER(C.c_float)),plan.token,
        selected.ctypes.data_as(C.POINTER(C.c_uint32)),len(selected),top_k,
        allowed.ctypes.data_as(C.POINTER(C.c_uint32)) if allowed is not None else None,
        len(allowed) if allowed is not None else -1,ids.ctypes.data_as(C.POINTER(C.c_uint32)),
        scores.ctypes.data_as(C.POINTER(C.c_float)),C.byref(stats))
    if n == -4:
        raise ValueError('Route plan is stale, consumed, or has a different query')
    if n == -3:
        raise ValueError('Frozen routing refuses live, remote, adaptive or multithread contexts')
    return n


class FrozenGlobalSearch(AnchorSearchGroup):
    """Opt-in global probe selection, with bounded persistent contexts.

    Requires immutable frozen handles and explicit embedding mappings. The
    budget is chosen over normalized representatives from every selected bank;
    zero probes on a bank is intentional, not a proof of an empty corpus.
    Rerank remains per bank. Each request reserves one context per bank while
    both phases execute. Close/drain and admission follow AnchorSearchGroup.
    """
    def __init__(self,indexes,*,global_probes,mappings=None,workers=1,max_requests=1,
                 rerank=400,context_memory_bytes=0):
        _bindings()
        self.global_probes=_integer(global_probes,1,4096,'global_probes')
        if any(index.live for index in indexes.values()):
            raise ValueError('FrozenGlobalSearch refuses live/fission indexes; use standard AnchorSearchGroup')
        super().__init__(indexes,mappings=mappings,workers=workers,max_requests=max_requests,
            max_contexts=len(indexes)*max_requests,
            nprobe={name:min(global_probes,index.anchor_count) for name,index in indexes.items()},
            rerank=rerank,context_memory_bytes=context_memory_bytes)

    def search(self,vector,*,pattern='*',top_k=10,allowed_ids=None,where=None):
        if where:
            raise ValueError('FrozenGlobalSearch accepts precomputed allowed_ids only; live metadata is not supported')
        began=time.perf_counter()
        with self._state:
            if self._closing:raise RuntimeError('Search group is closing or closed')
            if self._active>=self.max_requests:
                self._rejected+=1;raise BlockingIOError('Search capacity exhausted; retry later')
            self._active+=1;self._accepted+=1
        try:
            vector,top_k,planned=self._plan(vector,pattern,None,top_k,None,None)
            allowed_ids={} if allowed_ids is None else allowed_ids
            names={p[0] for p in planned}
            if not isinstance(allowed_ids,dict) or set(allowed_ids)-names:
                raise ValueError('allowed_ids must map selected index names to document IDs')
            with ExitStack() as stack:
                contexts={}
                for name,index,probes,rerank,_ in planned:
                    contexts[name]=stack.enter_context(self._contexts.lease((name,probes,rerank),
                        lambda index=index,probes=probes,rerank=rerank:index.context(
                            nprobe=probes,rerank=rerank,threads=1,memory_bytes=self.context_memory_bytes)))
                plans=self._phase({name:(query.route_frozen,(vector,),{})
                                   for name,query in contexts.items()})
                routes=sorted(((-score,name,cell) for name,plan in plans.items()
                               for cell,score in zip(plan.cells,plan.scores)))[:self.global_probes]
                selected={name:[] for name in contexts}
                for _,name,cell in routes:selected[name].append(cell)
                results=self._phase({name:(query.search_routed,(plans[name],selected[name]),
                    dict(top_k=top_k,allowed_ids=allowed_ids.get(name)))
                    for name,query in contexts.items()})
                hits=[];details=[]
                for name,(ids,scores,stats) in results.items():
                    hits.extend(dict(index=name,id=int(i),score=float(s)) for i,s in zip(ids,scores))
                    details.append(dict(index=name,selected_cells=selected[name],stats=stats,
                        route_ms=plans[name].route_ms,query_sha256=plans[name].query_sha256))
                hits.sort(key=lambda hit:(-hit['score'],hit['index'],hit['id']))
                return dict(hits=hits[:top_k],indexes=sorted(names),stats=details,
                    wall_ms=(time.perf_counter()-began)*1000,complete=True,mode='vector',
                    consistency='immutable_frozen_handles',experimental=True,
                    ranking_scope='union_of_globally_routed_candidates',
                    budget=dict(scope='global_probes',probes=len(routes),
                        rerank_scope='per_index',total_rerank=sum(p[3] for p in planned)),scheduler=self.stats())
        except BaseException:
            with self._state:self._failed+=1
            raise
        finally:
            with self._state:self._active-=1;self._state.notify_all()

    def _phase(self,calls):
        results={};failures={};futures={}
        try:
            for name,(function,args,kwargs) in calls.items():
                futures[name]=self._executor.submit(function,*args,**kwargs)
            for name,future in futures.items():
                try:results[name]=future.result()
                except Exception as exc:failures[name]=f'{type(exc).__name__}: {exc}'
        finally:
            # Keep leases alive until every submitted task has stopped, even
            # when submission or result collection itself is interrupted.
            if futures:wait(list(futures.values()))
        if failures:raise ShardSearchError(failures)
        return results
