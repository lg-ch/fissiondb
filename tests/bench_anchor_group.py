"""Private bounded 1/2/4-shard experiment; this is not a 113M/1B benchmark.

Run under a fresh cgroup to account for the shared page cache. The default
32,768 x 64d corpus is generated once and physically indexed in three layouts.
All layouts receive the same CRUD operations. Exact cosine references are
computed outside query timing. Every reported latency includes group planning,
executor wait, native search and deterministic global top-k reduction.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import resource
import statistics
import time

import numpy as np

from fissiondb import AnchorIndex
from fissiondb.anchor_group import AnchorSearchGroup
from fissiondb.mapping import IndexMapping


def write(path, value):
    with path.open('x') as stream:
        json.dump(value, stream, indent=2, allow_nan=False)
        stream.write('\n')


def normalize(rows):
    return (rows.astype('f8') / np.linalg.norm(rows.astype('f8'), axis=1)[:,None]).astype('f4')


def memory():
    row = next((r for r in Path('/proc/self/cgroup').read_text().splitlines() if r.startswith('0::')), None)
    result = {'rss_peak_bytes': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024}
    if row:
        root = Path('/sys/fs/cgroup') / row.split('::',1)[1].lstrip('/')
        for field in ('memory.current','memory.peak','memory.swap.current','memory.events'):
            path=root/field
            if path.exists():
                result[field] = path.read_text().strip()
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--count', type=int, default=32768)
    parser.add_argument('--dimension', type=int, default=64)
    parser.add_argument('--queries', type=int, default=64)
    parser.add_argument('--repeats', type=int, default=2)
    args=parser.parse_args()
    if args.count % 4 or args.count < 32768:
        parser.error('count must be a multiple of 4 and >=32768 to exercise ANN in each shard')
    args.output.mkdir(parents=True,exist_ok=False)
    rng=np.random.default_rng(20261206)
    vectors=normalize(rng.normal(size=(args.count+8,args.dimension)).astype('f4'))
    queries=normalize(rng.normal(size=(args.queries,args.dimension)).astype('f4'))
    dates=(2**53+np.arange(args.count+8)%1024).astype('i8')
    category=np.arange(args.count+8)%4 != 0
    active=np.ones(args.count+8,dtype=bool)
    mapping=IndexMapping(args.dimension,'anchor-group-benchmark-v1',{'category':'keyword','date':'timestamp'})
    where={'category':'yes','date':{'gte':2**53+16,'lt':2**53+1008}}
    writes=[]
    prepared=time.perf_counter()
    with ExitStack() as stack:
        layouts={}
        for parts in (1,2,4):
            indexes,identities={},{}
            for part in range(parts):
                name=f'part-{part}'
                index=stack.enter_context(AnchorIndex.create(args.output/f'layout-{parts}'/name,args.dimension,
                    ordered_fields=mapping.ordered_fields,cell_capacity=128,max_cells=4096,auto_pack_bytes=0))
                ids=np.arange(part*(args.count//parts),(part+1)*(args.count//parts))
                for start in range(0,len(ids),256):
                    batch=ids[start:start+256]
                    metadata=[{'category':'yes' if category[i] else 'no','date':int(dates[i])} for i in batch]
                    index.insert_batch(vectors[batch],metadata,group_commit=True)
                index.flush_fission()
                indexes[name]=index;identities[name]=list(map(int,ids))
            layouts[parts]=(indexes,identities)
        # Identical logical mutations on every physical layout.
        replacement=normalize(rng.normal(size=(1,args.dimension)).astype('f4'))[0]
        for parts,(indexes,identities) in layouts.items():
            def locate(global_id):
                part=global_id//(args.count//parts)
                return indexes[f'part-{part}'],global_id%(args.count//parts)
            index,local=locate(70)
            index.update(local,replacement,{'category':'yes','date':2**53+80})
            index,local=locate(100)
            index.set_metadata(local,{'category':'no','date':int(dates[100])})
            for global_id in (71,713):
                index,local=locate(global_id);index.delete(local);index.delete(local)
            for global_id in range(args.count,args.count+8):
                name=f'part-{(global_id-args.count)%parts}'
                local=indexes[name].insert(vectors[global_id],
                    {'category':'yes' if category[global_id] else 'no','date':int(dates[global_id])},
                    idempotency_key=f'append-{global_id}')
                assert local == len(identities[name])
                identities[name].append(global_id)
            writes.append({'parts':parts,'counts':{name:index.count for name,index in indexes.items()},
                           'fission':{name:index.fission_stats for name,index in indexes.items()}})
        vectors[70]=replacement;category[70]=True;dates[70]=2**53+80
        category[100]=False;active[[71,713]]=False
        eligible=active & category & (dates>=2**53+16) & (dates<2**53+1008)
        prep_seconds=time.perf_counter()-prepared
        truth_started=time.perf_counter()
        truth={}
        ambiguity=[]
        normalized=normalize(vectors).astype('f8')
        for qi,q in enumerate(queries):
            normalized_q=q.astype('f8')/np.linalg.norm(q.astype('f8'))
            scores=normalized@normalized_q
            for filtered,mask in ((False,active),(True,eligible)):
                valid=np.flatnonzero(mask)
                ordered=valid[np.lexsort((valid,-scores[valid]))]
                truth[(qi,filtered)]=list(map(int,ordered[:10]))
                if scores[ordered[9]]-scores[ordered[10]] < 2e-6:
                    ambiguity.append([qi,filtered,float(scores[ordered[9]]-scores[ordered[10]])])
        oracle_seconds=time.perf_counter()-truth_started
        write(args.output/'protocol.json',dict(schema=1,count=args.count,dimension=args.dimension,
            distinct_queries=args.queries,repeats=args.repeats,seed=20261206,
            source_sha256=hashlib.sha256(vectors.tobytes()).hexdigest(),
            query_sha256=hashlib.sha256(queries.tobytes()).hexdigest(),where=where,
            exact_oracle='float64 cosine; native vectors stored in float32; top10 tie global ID',
            ambiguity=ambiguity,preparation_seconds=prep_seconds,oracle_seconds=oracle_seconds,
            writes=writes,hardware_affinity=sorted(os.sched_getaffinity(0)),memory_before=memory(),
            workload='closed-loop, 64 held-out queries reused; 50% category+date, 50% unfiltered',
            budgets='per-index256/400 versus divided total256/400; ANN equivalence is measured, not assumed',
            native_library=os.environ.get('FISSIONDB_ANCHOR_LIBRARY')))
        cases=[]
        raw_path=args.output/'queries.jsonl'
        with raw_path.open('x') as raw:
            for parts,(indexes,identities) in layouts.items():
                for policy in (('per-index',) if parts==1 else ('per-index','divided-total')):
                    probes=256 if policy=='per-index' else 256//parts
                    rerank=400 if policy=='per-index' else 400//parts
                    for workers in (1,2):
                        for callers in (1,2,4):
                            case=f'p{parts}-{policy}-w{workers}-c{callers}'
                            with AnchorSearchGroup(indexes,mappings={name:mapping for name in indexes},
                                    workers=workers,max_requests=callers,max_contexts=parts*min(callers,workers),
                                    nprobe=probes,rerank=rerank) as group:
                                # One setup call per shard; warming is explicitly outside served samples.
                                warm=time.perf_counter()
                                group.search(queries[0],top_k=10,where=where)
                                warm=time.perf_counter()-warm
                                def one(sequence):
                                    qi=(sequence//2)%args.queries;filtered=bool(sequence%2)
                                    t=time.perf_counter()
                                    response=group.search(queries[qi],top_k=10,where=where if filtered else None)
                                    ms=(time.perf_counter()-t)*1000
                                    ids=[identities[h['index']][h['id']] for h in response['hits']]
                                    recall=len(set(ids)&set(truth[(qi,filtered)]))/10
                                    assert not set(ids)&{71,713}
                                    if filtered:assert all(eligible[i] for i in ids)
                                    return dict(case=case,sequence=sequence,query=qi,filtered=filtered,
                                        ids=ids,scores=[h['score'] for h in response['hits']],recall=recall,
                                        wall_ms=ms,response=response)
                                began=time.perf_counter()
                                with ThreadPoolExecutor(max_workers=callers) as clients:
                                    rows=list(clients.map(one,range(args.queries*args.repeats)))
                                seconds=time.perf_counter()-began
                                for row in rows:raw.write(json.dumps(row,allow_nan=False)+'\n')
                                raw.flush()
                                latency=[row['wall_ms'] for row in rows]
                                cases.append(dict(case=case,parts=parts,policy=policy,workers=workers,
                                    callers=callers,nprobe_per_index=probes,rerank_per_index=rerank,
                                    queries=len(rows),seconds=seconds,qps=len(rows)/seconds,
                                    median_ms=statistics.median(latency),p95_ms=float(np.percentile(latency,95)),
                                    max_ms=max(latency),recall=float(np.mean([row['recall'] for row in rows])),
                                    filtered_recall=float(np.mean([row['recall'] for row in rows if row['filtered']])),
                                    unfiltered_recall=float(np.mean([row['recall'] for row in rows if not row['filtered']])),
                                    warmup_seconds=warm,scheduler=group.stats(),memory=memory()))
                                print(json.dumps({k:cases[-1][k] for k in ('case','qps','p95_ms','recall')}),flush=True)
        write(args.output/'report.json',dict(status='complete',scope=f'private synthetic {args.count} x{args.dimension}d; not113M or1B',
            cases=cases,raw_sha256=hashlib.sha256(raw_path.read_bytes()).hexdigest(),memory=memory()))
    write(args.output/'terminal.json',dict(status='closed',memory=memory()))


if __name__=='__main__':
    main()
