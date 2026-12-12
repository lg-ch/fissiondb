#!/usr/bin/env python3
"""Bounded DEEP cosine oracle and frozen category/date search qualification.

Preparation and measurements run in separate cgroups. The 64 validation
queries are never used to choose the ANN parameters. This is a DEEP96d test,
not an extrapolation of the semantic113M experiment.
"""
import argparse
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import statistics
import struct
import sys
import time

import numpy as np

WORK = Path(__file__).resolve().parent
ROOT = WORK.parents[2]
sys.path.insert(0, str(ROOT/'scripts'))
from prepare import atomic, identity, memory
from fissiondb import AnchorIndex

DAY = 86400_000_000
EPOCH = 1704067200_000_000
QUERY_SOURCE = Path('/media/chatelet/mangrove/datasets/deep1b/query.10K.fbin')


def metadata(first, count):
    ids = np.arange(first, first+count, dtype=np.uint64)
    category = ((ids*np.uint64(2654435761) >> np.uint64(31)) & np.uint64(1)).astype('<u4')
    days = ((ids*np.uint64(11400714819323198485) >> np.uint64(32)) % np.uint64(365)).astype('<i8')
    dates = EPOCH + days*DAY
    valid = (ids % 11 != 0).astype('u1')
    return category, dates, valid


def panel():
    raw = QUERY_SOURCE.read_bytes()
    n, d = struct.unpack('<II', raw[:8])
    if (n, d) != (10000, 96) or len(raw) != 8+n*d*4:
        raise ValueError('Unexpected DEEP query source')
    rng = np.random.default_rng(20261206)
    selected = rng.choice(n, 80, replace=False)
    vectors = np.frombuffer(raw, '<f4', offset=8).reshape(n, d)[selected].copy()
    cases = []
    for i, qid in enumerate(selected):
        span = [7, 30, 90, 180][i % 4]
        start = int(rng.integers(0, 366-span))
        group = i % 2
        cases.append(dict(query_id=int(qid), split='calibration' if i < 16 else 'validation',
                          category=group, lower=EPOCH+start*DAY, upper=EPOCH+(start+span)*DAY,
                          where={'bench_group2':'g'+str(group),
                                 'published_at':{'gte':EPOCH+start*DAY, 'lt':EPOCH+(start+span)*DAY}}))
    return vectors, cases


def histogram(values):
    values = sorted(map(float, values))
    return dict(count=len(values), median=statistics.median(values),
                p95=values[math.ceil(.95*len(values))-1], maximum=values[-1])


def sha_file(path):
    digest=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda:stream.read(8*1024*1024),b''): digest.update(block)
    return digest.hexdigest()


def bind(proof):
    """Seal small artifacts and large-file identities; no invented payload hash."""
    report=json.loads((proof/'preparation.json').read_text())
    if identity(Path(report['base']))!=report['base_identity']:
        raise ValueError('Base changed since preparation')
    if sha_file(proof/'truth.npz')!=report['oracle']['artifact_sha256']:
        raise ValueError('Oracle artifact changed')
    vectors,cases=panel()
    if cases!=json.loads((proof/'cases.json').read_text()) or not np.array_equal(vectors,np.load(proof/'query-vectors.npy')):
        raise ValueError('Frozen query/predicate panel changed')
    index,residual,live=map(Path,(report['index'],report['residual'],report['live']))
    if sha_file(live/'base-tags.bin')!=report['metadata']['sha256']:
        raise ValueError('Base tags changed')
    small=[proof/'preparation.json',proof/'cases.json',proof/'query-vectors.npy',proof/'truth.npz']
    small += [index/name for name in ('meta.txt','anchors.bin','offs.bin','scale.bin')]
    small += [residual/'residual.meta',live/'ordered-fields.json']
    value=dict(small_sha256={str(path):sha_file(path) for path in small},
               large_identities={str(path):identity(path) for path in (Path(report['base']),residual/'res512.bin',live/'base-tags.bin')},
               note='Large payload identities bound after verified preparation; only listed small artifacts have full SHA256 here')
    path=proof/'binding.json'
    if path.exists():
        if json.loads(path.read_text())!=value: raise ValueError('Binding changed')
    else: atomic(path,value)
    return value


def check_limits():
    observed=memory()
    if not isinstance(observed.get('memory.max'),int) or observed['memory.max']>4_000_000_000:
        raise RuntimeError('Search requires an actual total4GB cgroup cap')
    if observed['memory.swap.max']!=0 or observed['memory.swap.current']!=0:
        raise RuntimeError('Search swap contract failed')
    if any(observed['memory.events'].get(k,0) for k in ('oom','oom_kill','oom_group_kill')):
        raise RuntimeError('Search OOM detected')
    if set(os.sched_getaffinity(0))!={5}:
        raise RuntimeError('Pilot singleCPU affinity is not enforced')
    return observed


def setup(base, index, proof, data, residual_existing=None):
    proof.mkdir(parents=True, exist_ok=True)
    data.mkdir(parents=True, exist_ok=True)
    n, d = struct.unpack('<II', base.open('rb').read(8))
    initial_base_identity=identity(base)
    if base.stat().st_size != 8+n*d*2:
        raise ValueError('Truncated served base')
    if (proof/'preparation.json').exists():
        raise RuntimeError('Preparation already exists; explicitly review its reuse')
    started = time.monotonic()
    residual, live = (residual_existing or data/'residual'), data/'live'
    if residual_existing:
        receipt=json.loads((residual/'attempt.json').read_text())
        if receipt['status']!='complete' or receipt['mode']!='materialize' or receipt['count']!=n or receipt['dimensions']!=d:
            raise ValueError('Fast residual lacks a successful matching receipt')
        if str(base.resolve())!=receipt['inputs']['base']['path'] or str(index.resolve())!=receipt['inputs']['index']['path']:
            raise ValueError('Fast residual belongs to different inputs')
        if sha_file(residual/'residual.meta')!=receipt['residual_meta_sha256']:
            raise ValueError('Fast residual metadata changed')
        for key in ('device','inode','size','mtime_ns','ctime_ns'):
            if identity(base)[key]!=receipt['inputs']['base'][key] or identity(residual/'res512.bin')[key]!=receipt['output_identity'][key]:
                raise ValueError('Fast source or payload identity changed')
    else:
        residual.mkdir(exist_ok=True)
        with AnchorIndex(index, base) as handle:
            handle.build_residual(residual)
    with AnchorIndex(index, base, residual_dir=residual, live_dir=live,
                     ordered_fields={'published_at':'timestamp'}, auto_pack_bytes=0):
        pass
    paths = {name:data/name for name in ('category.u32','date.i64','present.u8')}
    digests = {name:hashlib.sha256() for name in paths}
    streams = {name:path.open('xb',buffering=0) for name,path in paths.items()}
    try:
        for first in range(0,n,262144):
            arrays = metadata(first, min(262144,n-first))
            for name,array in zip(paths,arrays):
                raw=array.tobytes(); streams[name].write(raw); digests[name].update(raw)
        for stream in streams.values(): os.fsync(stream.fileno())
    finally:
        for stream in streams.values(): stream.close()
    spec=importlib.util.spec_from_file_location('billion_base_tags',ROOT/'work/fission-live-113m-20261205/build_base_tags.py')
    builder=importlib.util.module_from_spec(spec); spec.loader.exec_module(builder)
    # The original113M cap is a workload admission guard, not a file-format limit.
    # A private4-byte/row grouping scratch is admitted on the USB volume for1B.
    builder.MAX_GROUPED_BYTES = max(builder.MAX_GROUPED_BYTES,n*4)
    build = builder.build(live_dir=live, work_dir=data/'metadata-proof',
        category=paths['category.u32'], dates=paths['date.i64'], presence=paths['present.u8'],
        expected_hashes={'category':digests['category.u32'].hexdigest(),
                         'dates':digests['date.i64'].hexdigest(),'presence':digests['present.u8'].hexdigest()},
        block_rows=262144,disk_reserve_bytes=50_000_000_000)
    vectors,cases=panel()
    np.save(proof/'query-vectors.npy',vectors)
    atomic(proof/'cases.json',cases)
    exact = oracle(base,vectors,cases,proof)
    if identity(base)!=initial_base_identity:
        raise ValueError('Base identity changed during preparation/oracle')
    info=dict(status='complete',count=n,dimensions=d,base=str(base),index=str(index),
              residual=str(residual),live=str(live),base_identity=identity(base),
              query_source_identity=identity(QUERY_SOURCE),
              metadata_source_sha256={k:v.hexdigest() for k,v in digests.items()},
              metadata=build,oracle=exact,elapsed_seconds=time.monotonic()-started,memory=memory())
    atomic(proof/'preparation.json',info)
    bind(proof)
    return info


def oracle(base,vectors,cases,proof):
    started=time.monotonic()
    nq,d=vectors.shape
    queries=vectors.astype(np.float64)
    queries/=np.sqrt(np.einsum('ij,ij->i',queries,queries))[:,None]
    best_ids=[np.empty(0,dtype='<u4') for _ in cases]
    best_scores=[np.empty(0,dtype='float64') for _ in cases]
    eligible=np.zeros(nq,dtype=np.uint64)
    with base.open('rb',buffering=0) as source:
        n,dim=struct.unpack('<II',source.read(8))
        if dim != d: raise ValueError('Dimension mismatch')
        for first in range(0,n,32768):
            count=min(32768,n-first)
            raw=source.read(count*d*2)
            values=np.frombuffer(raw,'<f2').reshape(count,d).astype(np.float64)
            values/=np.sqrt(np.einsum('ij,ij->i',values,values))[:,None]
            scores=values @ queries.T
            category,dates,present=metadata(first,count)
            for q,case in enumerate(cases):
                selected=np.flatnonzero((category==case['category']) & (present!=0) &
                    (dates>=case['lower']) & (dates<case['upper']))
                eligible[q]+=len(selected)
                if not len(selected): continue
                local=scores[selected,q]
                if len(selected)>10:
                    cutoff=np.partition(local,len(local)-10)[len(local)-10]
                    take=np.flatnonzero(local>=cutoff)
                    selected,local=selected[take],local[take]
                ids=np.concatenate((best_ids[q],(selected+first).astype('<u4')))
                vals=np.concatenate((best_scores[q],local))
                order=np.lexsort((ids,-vals))[:10]
                best_ids[q],best_scores[q]=ids[order],vals[order]
            os.posix_fadvise(source.fileno(),8+first*d*2,len(raw),os.POSIX_FADV_DONTNEED)
            if first % (32768*64)==0:
                atomic(proof/'oracle-progress.json',dict(documents=first+count,total=n,
                                                        elapsed_seconds=time.monotonic()-started))
    if any(len(ids)!=10 for ids in best_ids): raise RuntimeError('Insufficient eligible truth rows')
    np.savez(proof/'truth.npz',ids=np.stack(best_ids),scores=np.stack(best_scores),eligible=eligible)
    result=dict(documents=n,queries=nq,precision='float64',metric='cosine of served FP16 rows',
                filtered=True,elapsed_seconds=time.monotonic()-started,memory=memory(),
                artifact_sha256=hashlib.sha256((proof/'truth.npz').read_bytes()).hexdigest())
    atomic(proof/'oracle.json',result)
    return result


def measure(proof,output):
    preparation=json.loads((proof/'preparation.json').read_text())
    if identity(Path(preparation['base'])) != preparation['base_identity']:
        raise ValueError('Served corpus identity changed')
    if output.exists(): raise FileExistsError(output)
    output.mkdir()
    binding=json.loads((proof/'binding.json').read_text())
    for path,digest in binding['small_sha256'].items():
        if sha_file(path)!=digest: raise ValueError('Small artifact changed: '+path)
    for path,expected in binding['large_identities'].items():
        if identity(Path(path))!=expected: raise ValueError('Large payload identity changed: '+path)
    check_limits()
    atomic(output/'measurement-contract.json',dict(binding_sha256=sha_file(proof/'binding.json'),
        script_sha256=sha_file(__file__),native_library_sha256=sha_file(os.environ['FISSIONDB_ANCHOR_LIBRARY']),
        cache_regime='Two retained passes following calibration; no explicit eviction',
        memory=memory(),affinity=sorted(os.sched_getaffinity(0))))
    cases=json.loads((proof/'cases.json').read_text())
    vectors=np.load(proof/'query-vectors.npy',allow_pickle=False)
    with np.load(proof/'truth.npz',allow_pickle=False) as data: truth=data['ids'].copy()
    opened=time.monotonic()
    index=AnchorIndex(preparation['index'],preparation['base'],residual_dir=preparation['residual'],
                      live_dir=preparation['live'],ordered_fields={'published_at':'timestamp'},auto_pack_bytes=0)
    if index.dim!=preparation['dimensions'] or index.count!=preparation['count']:
        index.close(); raise ValueError('Native count/dimension mismatch')
    open_seconds=time.monotonic()-opened
    calibrations=[]; chosen=None
    try:
        # Fixed in advance, increasing probe count. Rerank fixed400 throughout.
        for probes in (128,256,512,1024,2048,4096,8192):
            with index.context(nprobe=probes,rerank=400,threads=1,memory_bytes=1_000_000_000) as query:
                query.residual_io(direct=True)
                recalls=[];times=[]
                for i in range(16):
                    start=time.perf_counter(); ids,scores,stats=query.search(vectors[i],where=cases[i]['where'])
                    times.append((time.perf_counter()-start)*1000)
                    recalls.append(len(set(map(int,ids)) & set(map(int,truth[i])))/10)
                row=dict(nprobe=probes,rerank=400,recall=float(np.mean(recalls)),latency_ms=histogram(times))
                calibrations.append(row)
                if row['recall']>=.98:
                    chosen=row; break
        # A failed calibration is published as such; no validation-driven changes.
        if chosen is None:
            atomic(output/'report.json',dict(status='calibration_target_failed',calibrations=calibrations,memory=memory()))
            return
        atomic(output/'frozen.json',dict(chosen=chosen,calibrations=calibrations,validation_seen=False))
        rows=[]
        with (output/'queries.jsonl').open('x') as raw, index.context(nprobe=chosen['nprobe'],rerank=400,threads=1,memory_bytes=1_000_000_000) as query:
            query.residual_io(direct=True)
            for repeat in range(2):
                for i in range(16,80):
                    start=time.perf_counter(); ids,scores,stats=query.search(vectors[i],where=cases[i]['where'])
                    ms=(time.perf_counter()-start)*1000
                    ids=list(map(int,ids)); scores=list(map(float,scores))
                    if len(ids)!=len(set(ids)) or len(ids)!=10 or not np.isfinite(scores).all():
                        raise AssertionError('Invalid native top10')
                    doc=np.asarray(ids,dtype=np.uint64)
                    cat=((doc*np.uint64(2654435761)>>np.uint64(31))&np.uint64(1))
                    date=EPOCH+((doc*np.uint64(11400714819323198485)>>np.uint64(32))%np.uint64(365)).astype('<i8')*DAY
                    case=cases[i]
                    if not np.all((cat==case['category']) & (doc%11!=0) & (date>=case['lower']) & (date<case['upper'])):
                        raise AssertionError('Filter mismatch')
                    row=dict(repeat=repeat,query_id=case['query_id'],ids=ids,scores=scores,
                             served_ms=ms,recall=len(set(ids)&set(map(int,truth[i])))/10,stats=stats)
                    rows.append(row); raw.write(json.dumps(row,allow_nan=False)+'\n')
                    raw.flush(); os.fsync(raw.fileno())
        # Score audit is after all latency measurements, so it cannot warm
        # the next query's rerank reads. Each served score is checked exactly.
        maximum_error=0.; by_id={c['query_id']:i for i,c in enumerate(cases)}
        with open(preparation['base'],'rb',buffering=0) as source:
            for row in rows:
                values=np.stack([np.frombuffer(os.pread(source.fileno(),192,8+doc*192),'<f2').astype('float64') for doc in row['ids']])
                values/=np.sqrt(np.einsum('ij,ij->i',values,values))[:,None]
                vector=vectors[by_id[row['query_id']]].astype('float64'); vector/=np.linalg.norm(vector)
                maximum_error=max(maximum_error,float(np.max(np.abs(values@vector-np.asarray(row['scores'])))))
                if any(a<b for a,b in zip(row['scores'],row['scores'][1:])): raise AssertionError('Scores not sorted')
        if maximum_error>2e-6: raise AssertionError(('Served score differs',maximum_error))
        check_limits()
        report=dict(status='complete',count=preparation['count'],dimensions=96,validation_queries=64,
                    validation_measurements=len(rows),chosen=chosen,calibrations=calibrations,
                    recall=float(np.mean([r['recall'] for r in rows])),
                    served_ms=histogram([r['served_ms'] for r in rows]),open_seconds=open_seconds,
                    score_max_absolute_error=maximum_error,cache_regime='retained_after_calibration',
                    hardware_scope='GB10, USB SSD dataset/index, single-thread search',
                    affinity=sorted(os.sched_getaffinity(0)),memory=memory())
        atomic(output/'report.json',report)
    finally:
        index.close()
        atomic(output/'terminal-memory.json',memory())
        check_limits()


if __name__=='__main__':
    parser=argparse.ArgumentParser(); parser.add_argument('mode',choices=('prepare','measure','bind'))
    parser.add_argument('--base',type=Path);parser.add_argument('--index',type=Path)
    parser.add_argument('--proof',type=Path,required=True);parser.add_argument('--data',type=Path)
    parser.add_argument('--residual-existing',type=Path)
    parser.add_argument('--output',type=Path)
    args=parser.parse_args()
    result=(setup(args.base,args.index,args.proof,args.data,args.residual_existing) if args.mode=='prepare' else
            bind(args.proof) if args.mode=='bind' else measure(args.proof,args.output))
    print(json.dumps(result,default=str))
