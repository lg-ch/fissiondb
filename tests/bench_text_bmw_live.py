"""300k snapshot -> live BMW ingestion + four readers, hard 128 MiB/no swap.
Copies the source, never changes a reference index. JSONL samples stream to disk.
"""
import argparse
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import resource
import sqlite3
import statistics
import threading
import time

from text_bench_support import copy_database
from fissiondb import TextIndex
from fissiondb import _text_bmw as bmw

p=argparse.ArgumentParser()
p.add_argument('--source',type=Path,required=True)
p.add_argument('--output',type=Path,required=True)
p.add_argument('--append',type=int,default=5000)
p.add_argument('--reuse-projection',action='store_true')
p.add_argument('--save-ready',action='store_true',help='Preserve a private initialized 300k snapshot for repeat benchmarks')
p.add_argument('--check-every',type=int,default=0,help='Optional paired FTS5 checks during live load; 0 isolates BMW performance')
a=p.parse_args()
assert a.append > 0 and a.check_every >= 0
a.output.mkdir(parents=True,exist_ok=False)
cg=Path('/sys/fs/cgroup')/Path('/proc/self/cgroup').read_text().strip().split('::')[-1].lstrip('/')
assert (cg/'memory.max').read_text().strip()=='134217728'
assert (cg/'memory.swap.max').read_text().strip()=='0'
report=[]

def resources():
    return dict(max_rss_bytes=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024,
                **{k:(cg/k).read_text().strip() for k in ('memory.current','memory.peak','memory.max','memory.swap.max','memory.events')})

def emit(stage,**kw):
    row=dict(stage=stage,resources=resources(),**kw)
    report.append(row)
    (a.output/'progress.json').write_text(json.dumps(report,indent=2))
    print(json.dumps(row),flush=True)

def documents(start,end):
    for i in range(start,end):
        yield i,' '.join(['common','marker'+str(i%1000)]+['term'+str((i*31+j*137)%8192) for j in range(78)]),{'category':'group'+str(i%20),'year':2000+i%25}

panel=[('common',None),('common marker17',None),('common term731',None),
       ('common',{'category':'group1','year':('range',2005,2015)})]

def summarize(values):
    ordered=sorted(values)
    return dict(samples=len(ordered),median_ms=statistics.median(ordered),
                p95_ms=ordered[int(.95*(len(ordered)-1))],max_ms=ordered[-1])

emit('start',check_every=a.check_every,protocol='Same 300k synthetic texts; format-4 compact mutable tails with raw extrema; four search threads plus one writer; bounded 256-document transactions; 32MiB total SQLite cache; warm/mixed caches; no affinity; hard 128MiB cgroup including page cache, no swap. Reader think time 50ms; optional FTS5 reference checks use the same snapshot outside measured BMW call time; --check-every=0 disables reference scans during the timed phase.')
copy_database(a.source,a.output/'text.db')
with TextIndex(a.output/'text.db',cache_bytes=32*1024**2,readers=4) as t:
    assert t.stats()['documents']==300000
    start=time.perf_counter()
    if not a.reuse_projection:
        t.rebuild_block_max(progress=lambda s:emit('building',**s))
    else:
        t.upgrade_block_max()
    assert t.stats()['block_max_projection']['format']==4
    t.checkpoint()
    emit('ready',setup_wall_seconds=time.perf_counter()-start,stats=t.stats())
    if a.save_ready:
        copy_database(a.output/'text.db', a.output/'ready.db')
    # No full rebuild may occur during measured writes.
    def forbidden(*args,**kwargs):
        raise AssertionError('Full rebuild called during incremental ingestion')
    bmw.rebuild=forbidden
    baseline=[]
    for query,where in panel:
        times=[]
        for _ in range(16):
            start=time.perf_counter()
            result=t.search(query,where=where,backend='block-max-wand')
            times.append((time.perf_counter()-start)*1000)
        baseline.append(dict(query=query,where=where,**summarize(times)))
    emit('baseline',panel=baseline)
    done=threading.Event()
    barrier=threading.Barrier(5)
    lock=threading.Lock()
    samples=defaultdict(lambda:deque(maxlen=4096))
    counts=Counter();generations=set();verification_count=0
    live_start=None
    sample_file=(a.output/'live-queries.jsonl').open('w')
    def reader(worker):
        global verification_count
        barrier.wait()
        i=0
        while not done.is_set() or i<16:
            which=(i+worker)%len(panel)
            query,where=panel[which]
            started=time.perf_counter()
            with t._lease() as c:
                found=t._search(c,query,10,where,'any','block-max-wand')
                ms=(time.perf_counter()-started)*1000
                assert found[2]['backend']=='block-max-wand'
                checked=a.check_every>0 and i%a.check_every==0
                if checked:
                    reference=t._search(c,query,10,where,'any','fts5')
                    assert reference[:2]==found[:2],(query,reference,found)
            with lock:
                samples[which].append(ms)
                counts[which]+=1
                generations.add(found[2]['generation'])
                verification_count+=int(checked)
                sample_file.write(json.dumps(dict(worker=worker,query=query,where=where,ms=ms,
                    checked=checked,**found[2]))+'\n')
            i+=1
            done.wait(.05)
    def writer():
        barrier.wait()
        started=time.perf_counter()
        receipts=[]
        try:
            for offset in range(0,a.append,256):
                stop=min(offset+256,a.append)
                batch_start=time.perf_counter()
                assert t.upsert_batch(documents(300000+offset,300000+stop))==stop-offset
                state=t.stats()['block_max_projection']
                assert state['documents']==300000+stop
                receipts.append(dict(documents=stop-offset,batch_wall_seconds=time.perf_counter()-batch_start,
                                     generation=state['generation'],**state['last_update']))
                if len(receipts)%4==0:
                    emit('ingesting',appended=stop,seconds=time.perf_counter()-started,last_update=state['last_update'])
            seconds=time.perf_counter()-started
            return dict(appended=a.append,seconds=seconds,documents_per_second=a.append/seconds,batches=receipts)
        finally:
            done.set()
    io_before={k:int(v) for k,v in (line.split(':') for line in Path('/proc/self/io').read_text().splitlines())}
    start=time.perf_counter()
    with ThreadPoolExecutor(5) as pool:
        reads=[pool.submit(reader,i) for i in range(4)]
        write=pool.submit(writer)
        for f in reads:
            f.result()
        ingestion=write.result()
    sample_file.close()
    elapsed=time.perf_counter()-start
    io_after={k:int(v) for k,v in (line.split(':') for line in Path('/proc/self/io').read_text().splitlines())}
    emit('live',io_delta={k:io_after[k]-io_before[k] for k in io_after},wall_seconds=elapsed,ingestion=ingestion,queries=sum(counts.values()),
         queries_per_second=sum(counts.values())/elapsed,paired_reference_checks=verification_count,
         generations_observed=len(generations),generation_min=min(generations),generation_max=max(generations),
         panel=[dict(query=q,where=w,total_samples=counts[i],**summarize(samples[i])) for i,(q,w) in enumerate(panel)],
         stats=t.stats())
    # Mutations with changed average length, repeated IDs, new words and deletes.
    t.upsert_batch([(1,'common '*400+'newlive rarelive',{'category':'edited'}),
                    (3,'',{}),(7,'newlive',{}),(7,'common newlive',{})])
    t.delete(0)
    checked=0
    for query,where in panel+[('newlive rarelive',None),('common',{'category':'edited'})]:
        for mode in ['any','all']:
            with t._lease() as c:
                left=t._search(c,query,10,where,mode,'fts5')
                right=t._search(c,query,10,where,mode,'block-max-wand')
                assert left[:2]==right[:2]
            checked+=1
    emit('validated_mutations',exact_pairs=checked,stats=t.stats())
    t.checkpoint()
with TextIndex(a.output/'text.db',cache_bytes=32*1024**2) as reopened:
    assert reopened.stats()['documents']==300000+a.append-1
    assert reopened.search('newlive',backend='block-max-wand')[0]
    final=reopened.stats()
emit('complete',stats=final,closed_database_bytes=(a.output/'text.db').stat().st_size,
     source_sha256={str(path):hashlib.sha256(path.read_bytes()).hexdigest() for path in
                    map(Path,['scripts/fissiondb/text.py','scripts/fissiondb/_text_bmw.py','tests/bench_text_bmw_live.py','tests/text_bench_support.py'])})
(a.output/'report.json').write_text(json.dumps(report,indent=2))
