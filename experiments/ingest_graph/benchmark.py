#!/usr/bin/env python3
"""Read-only comparison of approximate versus exhaustive representative routing.

Uses actual checkpoint representatives and independent query vectors. This does
not rebuild document assignments or establish final document recall.
"""
import os
os.environ.update(OPENBLAS_NUM_THREADS='1',OMP_NUM_THREADS='1')
import argparse
import ctypes as C
import hashlib
import json
from pathlib import Path
import resource
import struct
import time
import numpy as np
from router import Router,compile_library

p=argparse.ArgumentParser()
p.add_argument('--collection',type=Path,required=True)
p.add_argument('--queries',type=Path,required=True)
p.add_argument('--output',type=Path,required=True)
p.add_argument('--degree',type=int,default=16)
p.add_argument('--build-ef',type=int,default=128)
p.add_argument('--ef',type=int,nargs='+',default=[32,64,128,256,512,1024])
p.add_argument('--query-count',type=int,default=512)
p.add_argument('--cpu',type=int,default=17)
p.add_argument('--sample-source',type=Path)
p.add_argument('--sample-count',type=int,default=500000)
a=p.parse_args();os.sched_setaffinity(0,{a.cpu});a.output.mkdir(parents=True,exist_ok=False)
def save(name,d):(a.output/name).write_text(json.dumps(d,indent=2))
def progress(**kw):save('progress.json',kw);print(json.dumps(kw),flush=True)
state_path=a.collection/'live/fission.state';state=state_path.read_bytes();header=struct.unpack_from('<16Q',state)
xx=C.CDLL('libxxhash.so.0');xx.XXH64.argtypes=[C.c_void_p,C.c_size_t,C.c_uint64];xx.XXH64.restype=C.c_uint64
assert xx.XXH64(state[:-8],len(state)-8,0)==struct.unpack_from('<Q',state,len(state)-8)[0]
assert header[1] in [1,2]
stored=int(header[8]);n=int(header[11]);meta=(a.collection/'meta.txt').read_text().split();dim=int(meta[8]) if len(meta)>8 else stored
source_description='Actual published fission representatives from 10M checkpoint'
if a.sample_source:
    source_description='First sampled raw corpus vectors quantized to representatives; NOT representatives produced by fission'
    n=a.sample_count;centers=np.empty((n,dim),np.int8);scales=np.empty(n,np.float32)
    source_hash=hashlib.sha256()
    with a.sample_source.open('rb') as stream:
        total,width=struct.unpack('<II',stream.read(8));assert total>=n and width==dim
        for start in range(0,n,4096):
            count=min(4096,n-start);raw=stream.read(count*dim*2);assert len(raw)==count*dim*2;source_hash.update(raw)
            x=np.frombuffer(raw,'<f2').reshape(count,dim).astype(np.float32)
            assert np.isfinite(x).all()
            scale=np.maximum(np.max(np.abs(x),axis=1,keepdims=True),1e-30)
            centers[start:start+count]=np.rint(np.clip(x*127/scale,-127,127)).astype(np.int8)
            scales[start:start+count]=(1/np.linalg.norm(centers[start:start+count].astype(np.float64),axis=1)).astype(np.float32)
            os.posix_fadvise(stream.fileno(),8+start*dim*2,len(raw),os.POSIX_FADV_DONTNEED)
    state=source_hash.digest()
else:
    offset=128+n*12
    centers=np.frombuffer(state,np.int8,count=n*stored,offset=offset).reshape(n,stored)[:,:dim].copy()
    scales=np.frombuffer(state,'<f4',count=n,offset=offset+n*stored).copy()
q=np.load(a.queries)[:a.query_count,:dim].astype(np.float32)
q/=np.maximum(np.linalg.norm(q,axis=1,keepdims=True),1e-30)
q8=np.rint(q*127/np.maximum(np.max(np.abs(q),axis=1,keepdims=True),1e-30)).astype(np.int8)
library=compile_library(a.output/'router.so');rows=[];repeats=2
with Router(centers,scales,library=library,degree=a.degree,build_ef=a.build_ef) as g:
    t=time.perf_counter()
    for end in range(4096,n+4096,4096):
        g.add(min(end,n));progress(phase='graph_build',nodes=g.count,total=n,seconds=time.perf_counter()-t)
    build_seconds=time.perf_counter()-t;memory=g.memory
    memory['rss_after_graph_bytes']=int(Path('/proc/self/status').read_text().split('VmRSS:')[1].split()[0])*1024
    truth=[];exact_ms=[]
    for query in q8:
        t=time.perf_counter_ns();ids,scores,_=g.search(query);exact_ms.append((time.perf_counter_ns()-t)/1e6);truth.append((ids,scores))
    for ef in a.ef:
        ef=min(ef,n);local=[]
        for repeat in range(repeats):
            for qi in np.random.default_rng(149+repeat).permutation(len(q8)):
                t=time.perf_counter_ns();ids,scores,dots=g.search(q8[qi],ef);ms=(time.perf_counter_ns()-t)/1e6
                wanted,expected=truth[qi]
                row=dict(ef=ef,query=int(qi),repeat=repeat,ms=ms,dots=dots,ids=ids.tolist(),exact_ids=wanted.tolist(),
                    top1=bool(ids[0]==wanted[0]),both=bool(np.array_equal(ids,wanted)),
                    recall_at_2=len(set(map(int,ids))&set(map(int,wanted)))/2,
                    normalized_score_regret=float((expected[0]-scores[0])/np.linalg.norm(q8[qi].astype(np.float64))))
                rows.append(row);local.append(row)
        progress(phase='query_config',ef=ef,completed=len(rows),top2_match=float(np.mean([r['both'] for r in local])),p50_ms=float(np.median([r['ms'] for r in local])))
results=[]
for ef in sorted(set(r['ef'] for r in rows)):
    group=[r for r in rows if r['ef']==ef]
    results.append(dict(ef=ef,top1_match=float(np.mean([r['top1'] for r in group])),both_cells_match=float(np.mean([r['both'] for r in group])),
        representative_recall_at_2=float(np.mean([r['recall_at_2'] for r in group])),
        p50_ms=float(np.median([r['ms'] for r in group])),p95_ms=float(np.percentile([r['ms'] for r in group],95)),
        mean_dot_products=float(np.mean([r['dots'] for r in group])),
        mean_cosine_regret=float(np.mean([r['normalized_score_regret'] for r in group]))))
report=dict(nodes=n,dimension=dim,degree=a.degree,build_ef=a.build_ef,build_seconds=build_seconds,representative_source=source_description,
    query_count=len(q8),repeats=repeats,cpu=a.cpu,results=results,memory=memory,
    exhaustive_p50_ms=float(np.median(exact_ms)),exhaustive_p95_ms=float(np.percentile(exact_ms,95)),
    maxrss_bytes=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024,
    state_sha256=hashlib.sha256(state).hexdigest() if not a.sample_source else None,
    sampled_vector_bytes_sha256=source_hash.hexdigest() if a.sample_source else None,queries_sha256=hashlib.sha256(a.queries.read_bytes()).hexdigest(),
    router_source_sha256=hashlib.sha256(Path(__file__).with_name('router.c').read_bytes()).hexdigest(),
    limitation='Static routing experiment only. Does not measure document recall or end-to-end ingestion. Other DGX workloads may be active; timings are preliminary, single-thread on CPU'+str(a.cpu))
save('report.json',report)
with (a.output/'queries.jsonl').open('w') as f:
    for row in rows:f.write(json.dumps(row)+'\n')
progress(phase='complete');print(json.dumps(report,indent=2))
