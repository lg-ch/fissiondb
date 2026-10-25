#!/usr/bin/env python3
"""Small end-to-end validation; not a 400M ingestion throughput measurement."""
import os
os.environ.update(OPENBLAS_NUM_THREADS='1',OMP_NUM_THREADS='1',FISSIONDB_INGEST_THREADS='1')
import argparse
import ctypes as C
import hashlib
import json
from pathlib import Path
import resource
import struct
import subprocess
import sys
import time
import numpy as np
ROOT=Path(__file__).resolve().parents[2]
p=argparse.ArgumentParser();p.add_argument('--output',type=Path,required=True);p.add_argument('--worker',choices=['scan','graph'])
p.add_argument('--rows',type=int,default=32768);a=p.parse_args();out=a.output
if a.worker:
    sys.path.insert(0,str(ROOT/'scripts'))
    from fissiondb import AnchorIndex
    from fissiondb._anchor_native import _lib
    os.sched_setaffinity(0,{16,17});x=np.load(out/'vectors.npy');queries=np.load(out/'queries.npy');truth=np.load(out/'gt.npy')
    name=os.environ['FISSIONDB_BENCHMARK_RUN'];root=out/name;root.mkdir()
    started=time.monotonic();progress=[]
    with AnchorIndex.create(root/'db',x.shape[1],cell_capacity=64,max_cells=4096,auto_pack_bytes=0) as index:
        t=time.monotonic()
        for first in range(0,len(x),128):
            index.insert_batch(x[first:first+128],group_commit=True)
            if first%4096==0:
                index.flush_fission();progress.append(dict(rows=min(first+128,len(x)),seconds=time.monotonic()-t,cells=index.fission_stats['cells']))
        index.flush_fission();build_seconds=time.monotonic()-t;native=index.fission_stats;graph=None
        if a.worker=='graph':
            _lib.anchor_index_experimental_graph_stats.argtypes=[C.c_void_p,C.POINTER(C.c_uint64)];stats=(C.c_uint64*4)()
            assert _lib.anchor_index_experimental_graph_stats(index._handle,stats)==0
            graph=dict(zip(['bytes','approximate_routes','scan_routes','dot_products'],map(int,stats)));assert graph['approximate_routes']>0
        fds=[os.open(root/'db/live'/name,os.O_RDONLY) for name in ['fission.codes','live.log','live.rows']]
        results=[]
        for probes in [128,512,1536]:
            scores=[];ms=[];entries=[]
            with index.context(nprobe=probes,rerank=400,threads=1) as ctx:
                ctx.residual_io(batch_cells=64,overlap=True,direct=True)
                for qi in np.random.default_rng(174).permutation(len(queries)):
                    for fd in fds:os.posix_fadvise(fd,0,0,os.POSIX_FADV_DONTNEED)
                    t=time.perf_counter_ns();ids,values,stats=ctx.search(queries[qi]);ms.append((time.perf_counter_ns()-t)/1e6)
                    scores.append(len(set(map(int,ids))&set(map(int,truth[qi])))/10);entries.append(stats['entries'])
            results.append(dict(probes=probes,rerank=400,recall=float(np.mean(scores)),p50_ms=float(np.median(ms)),p95_ms=float(np.percentile(ms,95)),mean_entries=float(np.mean(entries))))
        for fd in fds:os.close(fd)
    report=dict(mode=a.worker,graph_configuration=dict(ef=128,degree=16,build_ef=128,minimum_cells=64) if a.worker=='graph' else None,
        native_library_sha256=hashlib.sha256(Path(_lib._name).read_bytes()).hexdigest(),rows=len(x),dimension=x.shape[1],queries=len(queries),build_seconds=build_seconds,vectors_per_second=len(x)/build_seconds,
        native=native,graph=graph,search=results,progress=progress,maxrss_bytes=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024,
        limitations='32K small-build validation, forced cell capacity64; two GB10 cores16/17; ingestion thread1 plus fission worker. Not a scale benchmark.')
    (out/(name+'.json')).write_text(json.dumps(report,indent=2));print(json.dumps(report,indent=2));sys.exit()

out.mkdir(parents=True,exist_ok=False)
source=Path('/root/fissiondb-qdrant50m/base.f16bin')
with source.open('rb') as f:
    total,dim=struct.unpack('<II',f.read(8));assert total>=a.rows
    raw=f.read(a.rows*dim*2);x=np.frombuffer(raw,'<f2').reshape(a.rows,dim).astype(np.float32)
np.save(out/'vectors.npy',x)
q=np.load('/root/fission-qdrant10m-aws-20261003/queries/queries.npy')[:128,:dim].copy();np.save(out/'queries.npy',q)
v=x.astype(np.float64);v/=np.linalg.norm(v,axis=1,keepdims=True);w=q.astype(np.float64);w/=np.linalg.norm(w,axis=1,keepdims=True)
scores=w@v.T;gt=np.argsort(-scores,axis=1,kind='stable')[:,:10].astype(np.uint32);np.save(out/'gt.npy',gt)
del v,w,scores
runs=[]
for i,mode in enumerate(['scan','graph','graph','scan']):
    name=f'{i}-{mode}';library=ROOT/'libfissiondb_anchor.so' if mode=='scan' else ROOT/'build/ingest-graph/libgraph128.so'
    env=dict(os.environ,FISSIONDB_ANCHOR_LIBRARY=str(library),FISSIONDB_BENCHMARK_RUN=name)
    with (out/(name+'.log')).open('w') as log:
        subprocess.run([sys.executable,__file__,'--output',str(out),'--worker',mode],env=env,stdout=log,stderr=subprocess.STDOUT,check=True)
    report=json.loads((out/(name+'.json')).read_text());runs.append(report)
    print(json.dumps(dict(run=name,build_seconds=report['build_seconds'],qps=report['vectors_per_second'],graph=report['graph'],search=report['search'])),flush=True)
(out/'report.json').write_text(json.dumps(dict(runs=runs,source=str(source),query_source='Qdrant independent query prefix128; exhaustive float64 cosine on this exact32768-vector corpus',protocol='ABBA build and query; same vectors and queries. No source index was changed.'),indent=2))
