"""Small synthetic lexical sizing run, never a claim about real 100M corpora.
Run under a cgroup with MemoryMax=256M and MemorySwapMax=0.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import resource
import statistics
import sys
import time

from fissiondb import TextIndex

p=argparse.ArgumentParser()
p.add_argument('--output',type=Path,required=True)
p.add_argument('--rows',type=int,default=100_000)
p.add_argument('--cache-mib',type=int,default=32)
a=p.parse_args()
a.output.mkdir(parents=True,exist_ok=False)
cg=Path('/sys/fs/cgroup')/Path('/proc/self/cgroup').read_text().strip().split('::')[-1].lstrip('/')

def resources():
    return dict(max_rss_bytes=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024,
                **{k:(cg/k).read_text().strip() for k in ('memory.current','memory.peak','memory.max','memory.swap.max','memory.events') if (cg/k).exists()})

def io():
    return {k:int(v) for k,v in (line.split(':') for line in Path('/proc/self/io').read_text().splitlines())}

def emit(stage,**values):
    row=dict(stage=stage,resources=resources(),**values)
    print(json.dumps(row),flush=True)
    reports.append(row)
    (a.output/'progress.json').write_text(json.dumps(reports,indent=2))

def documents(first,end):
    for i in range(first,end):
        words=['common','marker'+str(i%1000)]
        words.extend('term'+str((i*31+j*137)%8192) for j in range(78))
        yield i,' '.join(words),{'category':'group'+str(i%20),'year':2000+i%25}

reports=[]
emit('baseline',rows=a.rows,cache_mib=a.cache_mib,protocol='Synthetic 80-token documents; no vectors; warm/mixed caches; four reader connections; no eviction; total-memory cgroup includes filesystem cache.')
start=time.perf_counter()
with TextIndex(a.output/'text.db',cache_bytes=a.cache_mib*1024**2,readers=4) as text:
    for first,end in [(0,a.rows//4),(a.rows//4,a.rows)]:
        t=time.perf_counter();text.upsert_batch(documents(first,end));text.checkpoint()
        emit('ingestion',rows=end,seconds=time.perf_counter()-t,stats=text.stats())
        panel=[]
        for query,where in [('marker17',None),('common',None),('term731',{'category':'group1','year':('range',2005,2015)})]:
            times=[];before=io()
            for _ in range(8):
                t=time.perf_counter();ids,_,_=text.search(query,where=where);times.append((time.perf_counter()-t)*1000)
            after=io()
            panel.append(dict(query=query,where=where,results=len(ids),median_ms=statistics.median(times),max_ms=max(times),read_bytes=after['read_bytes']-before['read_bytes']))
        emit('queries',rows=end,panel=panel)
    def reader(worker):
        timings=[]
        for i in range(24):
            t=time.perf_counter();text.search('marker'+str((worker*53+i)%1000));timings.append((time.perf_counter()-t)*1000)
        return timings
    t=time.perf_counter()
    with ThreadPoolExecutor(5) as pool:
        reads=[pool.submit(reader,i) for i in range(4)]
        write=pool.submit(text.upsert_batch,documents(a.rows,a.rows+2000))
        timings=[ms for f in reads for ms in f.result()]
        assert write.result()==2000
    emit('concurrent',seconds=time.perf_counter()-t,queries=len(timings),median_ms=statistics.median(timings),p95_ms=sorted(timings)[int(.95*(len(timings)-1))],stats=text.stats())
    text.checkpoint()
emit('complete',seconds=time.perf_counter()-start)
(a.output/'report.json').write_text(json.dumps(reports,indent=2))
