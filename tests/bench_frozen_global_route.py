"""Private frozen-only probe allocation experiment; no live/113M/1B claim."""
import argparse
import os
from pathlib import Path
parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('--output',type=Path,required=True)
parser.add_argument('--cpus',default='5,6,7,8')
args=parser.parse_args()
cpus=set(map(int,args.cpus.split(',')));os.sched_setaffinity(0,cpus)
assert os.sched_getaffinity(0)==cpus

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import hashlib
import json
import statistics
import struct
import subprocess
import time
import numpy as np
from fissiondb import AnchorIndex
from fissiondb.anchor_group import AnchorSearchGroup
from fissiondb.frozen_route import FrozenGlobalSearch
from fissiondb.mapping import IndexMapping
from bench_anchor_group import normalize,memory,write

ROOT=Path(__file__).resolve().parents[1]
args.output.mkdir(parents=True,exist_ok=False)
rng=np.random.default_rng(90721)
mapping=IndexMapping(64,'frozen-global-benchmark-v1')
cases=[];sources=[]
with (args.output/'queries.jsonl').open('x') as raw:
    for distribution in ('random','clustered'):
        vectors=rng.normal(size=(32768,64)).astype('f4')
        queries=rng.normal(size=(64,64)).astype('f4')
        if distribution=='clustered':
            vectors*=.20;queries*=.20
            for cluster in range(4):
                vectors[cluster*8192:(cluster+1)*8192,cluster]+=2
                queries[cluster*16:(cluster+1)*16,cluster]+=2
        vectors=normalize(vectors).astype('f2');queries=normalize(queries)
        truth=[];oracle_started=time.perf_counter()
        unit=vectors.astype('f8');unit/=np.linalg.norm(unit,axis=1,keepdims=True)
        for query in queries:
            scores=unit@(query.astype('f8')/np.linalg.norm(query.astype('f8')))
            truth.append(set(map(int,np.lexsort((np.arange(len(unit)),-scores))[:10])))
        oracle_seconds=time.perf_counter()-oracle_started
        prepared=time.perf_counter()
        with ExitStack() as stack:
            layouts={}
            for parts in (1,4):
                indexes={}
                for part in range(parts):
                    path=args.output/distribution/f'p{parts}-{part}';path.mkdir(parents=True)
                    base=path/'base.f16bin';rows=vectors[part*(32768//parts):(part+1)*(32768//parts)]
                    base.write_bytes(struct.pack('<II',*rows.shape)+rows.tobytes())
                    index=path/'index';index.mkdir()
                    subprocess.run([str(ROOT/'fissiondb-engine'),'abuild',str(base),str(index),str(512//parts),
                        '--m','2','--eps','999','--tqbits','4','--seed','52'],check=True,capture_output=True,
                        env={**os.environ,'OMP_NUM_THREADS':'1'})
                    with AnchorIndex(index,base) as native:native.build_residual(path/'residual')
                    indexes[f'p{part}']=stack.enter_context(AnchorIndex(index,base,residual_dir=path/'residual'))
                layouts[parts]=indexes
            sources.append(dict(distribution=distribution,count=32768,dim=64,queries=64,
                vector_sha256=hashlib.sha256(vectors.tobytes()).hexdigest(),
                query_sha256=hashlib.sha256(queries.tobytes()).hexdigest(),
                preparation_seconds=time.perf_counter()-prepared,oracle_seconds=oracle_seconds))
            for budget in (64,128,256):
                for mode in ('mono','uniform','global'):
                    parts=1 if mode=='mono' else 4;indexes=layouts[parts]
                    for callers in (1,4):
                        case=f'{distribution}-{mode}-p{budget}-c{callers}'
                        common=dict(mappings={name:mapping for name in indexes},workers=4,max_requests=callers,rerank=400)
                        if mode=='global':group=FrozenGlobalSearch(indexes,global_probes=budget,**common)
                        else:group=AnchorSearchGroup(indexes,nprobe=budget//parts,**common)
                        with group:
                            began=time.perf_counter();group.search(queries[0]);warm=time.perf_counter()-began
                            def one(sequence):
                                qi=sequence%64;began=time.perf_counter()
                                response=group.search(queries[qi]);elapsed=(time.perf_counter()-began)*1000
                                ids=[int(h['index'][1:])*(32768//parts)+h['id'] for h in response['hits']]
                                return dict(case=case,sequence=sequence,query=qi,ids=ids,
                                    scores=[h['score'] for h in response['hits']],recall=len(set(ids)&truth[qi])/10,
                                    wall_ms=elapsed,response=response)
                            began=time.perf_counter()
                            with ThreadPoolExecutor(max_workers=callers) as clients:rows=list(clients.map(one,range(256)))
                            elapsed=time.perf_counter()-began
                            for row in rows:raw.write(json.dumps(row,allow_nan=False)+'\n')
                            raw.flush();latency=[r['wall_ms'] for r in rows]
                            cases.append(dict(case=case,distribution=distribution,mode=mode,parts=parts,budget=budget,
                                callers=callers,workers=4,queries=len(rows),seconds=elapsed,qps=len(rows)/elapsed,
                                median_ms=statistics.median(latency),p95_ms=float(np.percentile(latency,95)),
                                recall=float(np.mean([r['recall'] for r in rows])),warmup_seconds=warm,
                                memory=memory(),scheduler=group.stats()))
                            print(json.dumps({k:cases[-1][k] for k in ('case','qps','p95_ms','recall')}),flush=True)
write(args.output/'protocol.json',dict(scope='synthetic32k64d frozen-only; neither live nor113M/1B',
    sources=sources,seed=90721,hardware_affinity=sorted(os.sched_getaffinity(0)),
    filters='none in throughput comparison; allowed-ID correctness tested separately',
    corpus='same vectors/IDs per distribution; one512-anchor bank vs four128-anchor banks',
    scoring='native cosine; float64 oracle over stored float16 vectors',
    routing='uniform uses existing int8 dot; global uses normalized loaded int8 representative cosine',
    caps='equal total probe budgets64/128/256; rerank400 per index; global rerank is not implemented',
    workload='64 distinct held-out queries x4 repeats; callers1/4, workers4; retained cache',
    native_library=os.environ.get('FISSIONDB_ANCHOR_LIBRARY')))
write(args.output/'report.json',dict(status='complete',cases=cases,memory=memory(),
    raw_sha256=hashlib.sha256((args.output/'queries.jsonl').read_bytes()).hexdigest()))
