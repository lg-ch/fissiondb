#!/usr/bin/env python3
"""Actual113M reader topology sweep, same logical corpus and fixed ANN budget.

No distributed replica claim. A replica here is a separate prepared read-only
bank/AnchorIndex; contexts within one bank share its immutable index memory.
Closed-loop clients issue one request at a time. Opening, cache eviction and
warmup are outside served latency, inside the total cgroup RAM observation.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import statistics
import sys
import threading
import time

import numpy as np

WORK=Path(__file__).resolve().parent
ROOT=WORK.parents[2]
OLD=ROOT/'work/fission-delayed-publication-113m-20261206'
sys.path[:0]=[str(ROOT/'scripts'),str(OLD),str(WORK.parent/'billion')]
from fissiondb import AnchorIndex
from generation import export,stats as generation_stats
from mask import stats as mask_stats
from prepare import atomic,identity,memory

SOURCE_CONFIG=json.loads((OLD/'runs/steady-a1/config.json').read_text())
TAGS=ROOT/'work/fission-live-113m-20261205/data/live/base-tags.bin'
LIBRARY=OLD/'native-a1/libfission-generation.so'


def sha(path):
    digest=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda:stream.read(8*1024*1024),b''):digest.update(block)
    return digest.hexdigest()


def opened(live):
    return AnchorIndex(SOURCE_CONFIG['index'],SOURCE_CONFIG['base'],
        residual_dir=SOURCE_CONFIG['residual'],live_dir=live,
        ordered_fields={'published_at':'timestamp'},fission_cell_capacity=2048,
        fission_max_cells=300000,auto_pack_bytes=0)


def setup():
    data=WORK/'data'
    if data.exists():raise FileExistsError('Private topology preparation already exists')
    if shutil.disk_usage(WORK).free<50_000_000_000+TAGS.stat().st_size:
        raise RuntimeError('Disk reserve admission failed')
    data.mkdir()
    writer=data/'writer'
    with opened(writer):pass
    before=identity(TAGS)
    copied=writer/'base-tags.bin'
    shutil.copyfile(TAGS,copied)
    with copied.open('rb') as stream:os.fsync(stream.fileno())
    digest=sha(copied)
    if digest!='1301a445231d6ed4b2bd263ba53e5bd1ac454bfac915e00044bd83b49017de89' or identity(TAGS)!=before:
        raise ValueError('Metadata source differs from the frozen113M benchmark')
    banks=[]
    with opened(writer) as index:
        if index.count!=113_520_750:raise ValueError('Wrong corpus count')
        for number in range(4):
            path=data/f'bank-{number}'
            path.mkdir()
            shutil.copyfile(writer/'ordered-fields.json',path/'ordered-fields.json')
            result=export(index,path,number+1)
            if result['total_count']!=113_520_750 or result['journal_end']!=64:
                raise ValueError('Prepared bank contains unexpected live data')
            banks.append(dict(path=str(path),generation=number+1,native=result,
                              seal_sha256=sha(path/'generation.seal')))
    sources=[Path(SOURCE_CONFIG['base']),Path(SOURCE_CONFIG['residual'])/'res512.bin',copied]
    prepared=dict(status='complete',banks=banks,source_identities={str(p):identity(p) for p in sources},
        immutable_small_sha256={str(Path(SOURCE_CONFIG['index'])/name):sha(Path(SOURCE_CONFIG['index'])/name)
                               for name in ('anchors.bin','offs.bin','scale.bin','meta.txt')},
        library_sha256=sha(LIBRARY),truth_sha256=sha(SOURCE_CONFIG['truth']),cases_sha256=sha(SOURCE_CONFIG['cases']),
        metadata_sha256=digest,memory=memory())
    atomic(WORK/'prepared.json',prepared)
    return prepared


def limits(cpus):
    observed=memory()
    if not isinstance(observed.get('memory.max'),int) or observed['memory.max']>4_000_000_000:
        raise RuntimeError('Total cgroup4GB cap absent')
    if observed['memory.swap.max'] or observed['memory.swap.current']:
        raise RuntimeError('Swap is enabled/used')
    if any(observed['memory.events'].get(k,0) for k in ('oom','oom_kill','oom_group_kill')):
        raise RuntimeError('OOM detected')
    if sorted(os.sched_getaffinity(0))!=cpus:raise RuntimeError('CPU affinity mismatch')
    return observed


def distribution(values):
    values=sorted(map(float,values))
    return dict(count=len(values),median=statistics.median(values),p95=values[math.ceil(.95*len(values))-1],maximum=values[-1])


def run(name,replicas,clients,cpus):
    if not 1<=replicas<=clients<=4:raise ValueError('Invalid topology')
    result=WORK/name
    if result.exists():raise FileExistsError(result)
    result.mkdir()
    preparation=json.loads((WORK/'prepared.json').read_text())
    if sha(LIBRARY)!=preparation['library_sha256']:raise ValueError('Native library changed')
    for path,expected in preparation['source_identities'].items():
        if identity(Path(path))!=expected:raise ValueError('Large source changed: '+path)
    for path,digest in preparation['immutable_small_sha256'].items():
        if sha(path)!=digest:raise ValueError('Immutable index changed: '+path)
    if sha(SOURCE_CONFIG['truth'])!=preparation['truth_sha256'] or sha(SOURCE_CONFIG['cases'])!=preparation['cases_sha256']:
        raise ValueError('Reference panel changed')
    limits(cpus)
    # Release only these immutable corpus/index files, never global drop_caches.
    evicted=time.monotonic()
    paths=list(preparation['source_identities'])+list(preparation['immutable_small_sha256'])
    for path in paths:
        fd=os.open(path,os.O_RDONLY)
        try:os.posix_fadvise(fd,0,0,os.POSIX_FADV_DONTNEED)
        finally:os.close(fd)
    eviction_seconds=time.monotonic()-evicted
    with np.load(SOURCE_CONFIG['truth'],allow_pickle=False) as t:
        vectors=t['queries'].copy(); truth=t['ids'][0,:,:10].copy()
        validation=list(map(int,np.flatnonzero(t['splits']=='validation')))
        calibration=list(map(int,np.flatnonzero(t['splits']=='calibration')))
    cases=json.loads(Path(SOURCE_CONFIG['cases']).read_text())['cases'][0]['queries']
    indexes=[]; contexts=[]; records=[]; lock=threading.Lock()
    try:
        started=time.monotonic()
        for bank in preparation['banks'][:replicas]:
            path=Path(bank['path'])
            if sha(path/'generation.seal')!=bank['seal_sha256']:raise ValueError('Bank seal changed')
            index=opened(path);indexes.append(index)
            state=generation_stats(index)
            if state['readonly']!=1 or state['generation']!=bank['generation'] or state['total_count']!=113_520_750:
                raise ValueError('Replica generation/count mismatch')
        opening_seconds=time.monotonic()-started
        for i in range(clients):
            query=indexes[i%replicas].context(nprobe=12288,rerank=400,threads=1,memory_bytes=1_000_000_000)
            query.residual_io(direct=True);contexts.append(query)
        warm=time.monotonic()
        for i,query in enumerate(contexts):
            ordinal=calibration[i%len(calibration)]
            query.search(vectors[ordinal],where=cases[ordinal]['where'])
            mask_stats(query,True)
        warm_seconds=time.monotonic()-warm
        barrier=threading.Barrier(clients+1)
        def client(number):
            query=contexts[number]
            barrier.wait()
            for step in range(number,128,clients):
                ordinal=validation[step%64]
                request_started=time.perf_counter()
                ids,scores,stats=query.search(vectors[ordinal],where=cases[ordinal]['where'])
                ended=time.perf_counter()
                ids=list(map(int,ids));scores=list(map(float,scores))
                if len(ids)!=10 or len(set(ids))!=10 or not np.isfinite(scores).all():
                    raise ValueError('Invalid result')
                mask=mask_stats(query,True)
                row=dict(step=step,client=number,replica=number%replicas,query_id=cases[ordinal]['query_id'],
                         ids=ids,scores=scores,served_ms=(ended-request_started)*1000,
                         recall=len(set(ids)&set(map(int,truth[ordinal])))/10,native=stats,mask=mask)
                with lock:
                    records.append(row)
                    raw.write(json.dumps(row,allow_nan=False)+'\n');raw.flush()
        with (result/'queries.jsonl').open('x') as raw, ThreadPoolExecutor(max_workers=clients) as executor:
            futures=[executor.submit(client,i) for i in range(clients)]
            begin=time.perf_counter();barrier.wait()
            for future in futures:future.result()
            elapsed=time.perf_counter()-begin
            raw.flush();os.fsync(raw.fileno())
        # All top10 results must be deterministic across repeats/replicas.
        expected={}
        for row in records:
            signature=(row['ids'],row['scores'])
            if row['query_id'] in expected and signature!=expected[row['query_id']]:
                raise ValueError('Replica/context results differ')
            expected[row['query_id']]=signature
        after=limits(cpus)
        report=dict(status='complete',scope='113M base, query-only local prepared reader banks; no writer overlap or network',
            replicas=replicas,clients=clients,contexts=clients,cpus=cpus,corpus_count=113_520_750,dimensions=1024,
            nprobe=12288,rerank=400,queries=128,distinct_queries=64,elapsed_seconds=elapsed,qps=128/elapsed,
            served_ms=distribution(r['served_ms'] for r in records),recall=float(np.mean([r['recall'] for r in records])),
            opening_seconds=opening_seconds,eviction_seconds=eviction_seconds,warmup_seconds=warm_seconds,
            cache_regime='targeted file eviction before open; one excluded warmup per context then retained',
            queue_model='closed-loop, one outstanding request per client; no unbounded executor request queue',
            memory=after,library_sha256=preparation['library_sha256'],code_sha256=sha(__file__))
        atomic(result/'report.json',report)
        return report
    finally:
        for query in reversed(contexts):query.close()
        for index in reversed(indexes):index.close()
        atomic(result/'terminal-memory.json',memory())


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('mode',choices=('prepare','run'))
    parser.add_argument('--name');parser.add_argument('--replicas',type=int);parser.add_argument('--clients',type=int)
    parser.add_argument('--cpus',default='5');args=parser.parse_args()
    print(json.dumps(setup() if args.mode=='prepare' else run(args.name,args.replicas,args.clients,list(map(int,args.cpus.split(','))))))
