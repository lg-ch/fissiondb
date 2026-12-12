"""CPU/worker follow-up on an existing private bench_anchor_group corpus.

No new insertion or build. Run one fresh cgroup per CPU mask, with BLAS/OMP
threads=1. The source/oracle is regenerated and checked against the first run.
"""
import argparse
import os
from pathlib import Path

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--source', type=Path, required=True)
parser.add_argument('--output', type=Path, required=True)
parser.add_argument('--cpus', required=True)
args = parser.parse_args()
cpus = set(map(int, args.cpus.split(',')))
os.sched_setaffinity(0, cpus)
assert os.sched_getaffinity(0) == cpus

# Import numeric/native runtimes only after setting the CPU mask.
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import hashlib
import json
import statistics
import time

import numpy as np
from fissiondb import AnchorIndex
from fissiondb.anchor_group import AnchorSearchGroup
from fissiondb.mapping import IndexMapping
from bench_anchor_group import normalize, memory, write

args.output.mkdir(parents=True, exist_ok=False)
protocol = json.loads((args.source/'protocol.json').read_text())
count, dim, nq = protocol['count'], protocol['dimension'], protocol['distinct_queries']
rng = np.random.default_rng(protocol['seed'])
vectors = normalize(rng.normal(size=(count+8,dim)).astype('f4'))
queries = normalize(rng.normal(size=(nq,dim)).astype('f4'))
vectors[70] = normalize(rng.normal(size=(1,dim)).astype('f4'))[0]
assert hashlib.sha256(vectors.tobytes()).hexdigest() == protocol['source_sha256']
assert hashlib.sha256(queries.tobytes()).hexdigest() == protocol['query_sha256']
dates = (2**53+np.arange(count+8)%1024).astype('i8'); dates[70] = 2**53+80
category = np.arange(count+8)%4 != 0; category[70]=True; category[100]=False
active = np.ones(count+8, dtype=bool); active[[71,713]]=False
eligible = active & category & (dates>=2**53+16) & (dates<2**53+1008)
truth = {}
began = time.perf_counter()
for qi, q in enumerate(queries):
    scores = normalize(vectors).astype('f8') @ (q.astype('f8')/np.linalg.norm(q.astype('f8')))
    for filtered,mask in ((False,active),(True,eligible)):
        valid = np.flatnonzero(mask)
        truth[qi,filtered] = set(map(int,valid[np.lexsort((valid,-scores[valid]))][:10]))
oracle_seconds = time.perf_counter()-began
mapping = IndexMapping(dim,'anchor-group-benchmark-v1',{'category':'keyword','date':'timestamp'})
hardware = {}
for cpu in sorted(cpus):
    path=Path(f'/sys/devices/system/cpu/cpu{cpu}')
    hardware[cpu]={key:(path/key).read_text().strip() for key in
        ('cpu_capacity','topology/core_id','topology/cluster_id','cpufreq/cpuinfo_max_freq') if (path/key).exists()}
write(args.output/'protocol.json',dict(source=str(args.source),source_sha256=protocol['source_sha256'],
    query_sha256=protocol['query_sha256'],count=count,dimension=dim,distinct_queries=nq,
    hardware_affinity=sorted(os.sched_getaffinity(0)),hardware=hardware,oracle_seconds=oracle_seconds,
    policy='per-index256/400 only; no validation retuning',
    workload='64 queries x2 filters x4 repetitions per case; closed-loop; warm retained',
    native_library=os.environ.get('FISSIONDB_ANCHOR_LIBRARY')))
cases=[]
with ExitStack() as stack, (args.output/'queries.jsonl').open('x') as raw:
    layouts={}
    for parts in (1,4):
        indexes={};identities={}
        for part in range(parts):
            name=f'part-{part}'; path=args.source/f'layout-{parts}'/name
            indexes[name]=stack.enter_context(AnchorIndex(path,path/'base.f16bin',residual_dir=path/'residual',
                live_dir=path/'live',fission_cell_capacity=128,fission_max_cells=4096,auto_pack_bytes=0))
            identities[name]=list(range(part*(count//parts),(part+1)*(count//parts)))
            identities[name]+=list(range(count+part,count+8,parts))
            assert indexes[name].count == len(identities[name])
        layouts[parts]=(indexes,identities)
    for parts,(indexes,identities) in layouts.items():
        for workers in (1,2,4):
            for callers in (1,4):
                case=f'cpu{len(cpus)}-p{parts}-w{workers}-c{callers}'
                with AnchorSearchGroup(indexes,mappings={name:mapping for name in indexes},workers=workers,
                        max_requests=callers,max_contexts=parts*min(callers,workers),nprobe=256,rerank=400) as group:
                    warm=time.perf_counter();group.search(queries[0],top_k=10,where=protocol['where'])
                    warm=time.perf_counter()-warm
                    def one(sequence):
                        qi=(sequence//2)%nq;filtered=bool(sequence%2)
                        started=time.perf_counter()
                        response=group.search(queries[qi],top_k=10,where=protocol['where'] if filtered else None)
                        elapsed=(time.perf_counter()-started)*1000
                        ids=[identities[h['index']][h['id']] for h in response['hits']]
                        assert not set(ids)&{71,713}
                        if filtered:assert all(eligible[i] for i in ids)
                        return dict(case=case,sequence=sequence,query=qi,filtered=filtered,
                            ids=ids,scores=[h['score'] for h in response['hits']],
                            recall=len(set(ids)&truth[qi,filtered])/10,wall_ms=elapsed,response=response)
                    started=time.perf_counter()
                    with ThreadPoolExecutor(max_workers=callers) as clients:
                        rows=list(clients.map(one,range(nq*2*4)))
                    seconds=time.perf_counter()-started
                    for row in rows:raw.write(json.dumps(row,allow_nan=False)+'\n')
                    raw.flush()
                    latency=[r['wall_ms'] for r in rows]
                    cases.append(dict(case=case,cpus=sorted(cpus),parts=parts,workers=workers,callers=callers,
                        queries=len(rows),seconds=seconds,qps=len(rows)/seconds,median_ms=statistics.median(latency),
                        p95_ms=float(np.percentile(latency,95)),recall=float(np.mean([r['recall'] for r in rows])),
                        warmup_seconds=warm,scheduler=group.stats(),memory=memory()))
                    print(json.dumps({k:cases[-1][k] for k in ('case','qps','p95_ms','recall')}),flush=True)
write(args.output/'report.json',dict(status='complete',scope='private synthetic32768x64d; not113M or1B',
    cases=cases,memory=memory(),raw_sha256=hashlib.sha256((args.output/'queries.jsonl').read_bytes()).hexdigest()))
