"""Opt-in ABBA comparison on a quiescent adaptive index. No index rebuild.

Run in a separate cgroup with at least enough RAM for the compact code snapshot.
This is a benchmark driver, not a pytest test; large measurements are explicit.
"""
import os
os.environ.update(OPENBLAS_NUM_THREADS='1',OMP_NUM_THREADS='1',FISSIONDB_INGEST_THREADS='1')
import argparse
import hashlib
import json
from pathlib import Path
import resource
import time
import numpy as np
from fissiondb import AnchorIndex
from fissiondb._anchor_native import _lib

p=argparse.ArgumentParser()
p.add_argument('--collection',type=Path,required=True)
p.add_argument('--queries',type=Path,required=True)
p.add_argument('--truth',type=Path,required=True)
p.add_argument('--output',type=Path,required=True)
p.add_argument('--cache-budget',type=int,default=2_000_000_000)
p.add_argument('--require-memory-max',type=int,default=2_500_000_000)
p.add_argument('--expected-count',type=int,default=10_000_000)
p.add_argument('--cpu',type=int,default=5)
p.add_argument('--nprobe',type=int,nargs='+',default=[1536,1024])
p.add_argument('--query-count',type=int,default=512)
a=p.parse_args();os.sched_setaffinity(0,{a.cpu});a.output.mkdir(parents=True,exist_ok=False)
cg=Path('/sys/fs/cgroup')/Path('/proc/self/cgroup').read_text().strip().split('::')[-1].lstrip('/')
assert (cg/'memory.swap.max').read_text().strip()=='0','Disable swap for the comparison'
assert int((cg/'memory.max').read_text())<=a.require_memory_max,'Run in the documented memory cgroup'
q=np.load(a.queries)[:a.query_count];truth=np.load(a.truth)['ids'][:len(q),:10]
assert len(q)==len(truth) and len(q)>0
rng=np.random.default_rng(20261025);rows=[];reference={};loads=[];phases=[];memory_samples=[]
def checksum(path):return hashlib.sha256(path.read_bytes()).hexdigest()
def atom(name,value):
    tmp=a.output/(name+'.tmp');tmp.write_text(json.dumps(value,indent=2));tmp.replace(a.output/name)
def ios():return {k:int(v) for k,v in (line.split(':') for line in Path('/proc/self/io').read_text().splitlines())}
def competing_benchmarks():
    active=[]
    for entry in Path('/proc').iterdir():
        if not entry.name.isdigit() or int(entry.name)==os.getpid():continue
        try:
            if not (entry/'comm').read_text().startswith('python'):continue
            args=(entry/'cmdline').read_bytes().split(b'\0')
            if len(args)>1 and Path(os.fsdecode(args[1])).name.startswith('bench_'):
                active.append(dict(pid=int(entry.name),script=os.fsdecode(args[1])))
        except (OSError,ValueError):continue
    return active

def memory_sample(label,run=None,mode=None,nprobe=None):
    competitors=competing_benchmarks()
    assert not competitors, f'Concurrent benchmark detected; discard this run: {competitors}'
    status={k:v.strip() for k,v in (line.split(':',1) for line in Path('/proc/self/status').read_text().splitlines() if ':' in line)}
    memstat={k:int(v) for k,v in (line.split() for line in (cg/'memory.stat').read_text().splitlines())}
    row=dict(label=label,run=run,mode=mode,nprobe=nprobe,completed=len(rows),
        rss_bytes=int(status['VmRSS'].split()[0])*1024,
        anonymous_rss_bytes=int(status['RssAnon'].split()[0])*1024,
        cgroup_bytes=int((cg/'memory.current').read_text()),
        cgroup_anon_bytes=memstat['anon'],cgroup_file_bytes=memstat['file'],
        cgroup_kernel_bytes=memstat.get('kernel',0))
    memory_samples.append(row)
    return row
atom('progress.json',dict(phase='opening'))
memory_sample('before_open')
opened=time.monotonic()
with AnchorIndex(a.collection,a.collection/'base.f16bin',residual_dir=a.collection/'residual',
                 live_dir=a.collection/'live',auto_pack_bytes=0) as index:
    assert index.fission and index.count==a.expected_count
    with (a.collection/'base.f16bin').open('rb') as frozen:
        assert int.from_bytes(frozen.read(4),'little')==0,'Use an adaptive-only collection'
    index.flush_fission();open_seconds=time.monotonic()-opened;topology=index.fission_stats
    assert topology['pending_cells']==0 and topology['preparing']==0
    memory_sample('after_open')
    estimate=index.residual_cache_stats
    assert estimate['required_bytes']<=a.cache_budget
    fds=[os.open(a.collection/'live'/name,os.O_RDONLY) for name in ('fission.codes','live.log','live.rows')]
    for fd in fds:os.fsync(fd)
    try:
        with (a.output/'queries.jsonl').open('x') as raw:
            for run,mode in enumerate(('nvme','ram','ram','nvme')):
                if mode=='nvme':index.cache_residual_codes(0)
                elif index.residual_cache_stats['allocated_bytes']==0:
                    t=time.monotonic();loaded=index.cache_residual_codes(a.cache_budget)
                    loads.append(dict(seconds=time.monotonic()-t,allocation=loaded,memory=memory_sample('after_cache_load',run,mode)))
                memory_sample('phase_begin',run,mode)
                phase=dict(run=run,mode=mode,cache=index.residual_cache_stats,
                    memory_current_before=(cg/'memory.current').read_text().strip(),
                    rss_before=Path('/proc/self/status').read_text().split('VmRSS:')[1].splitlines()[0].strip())
                for nprobe in a.nprobe:
                    with index.context(nprobe=nprobe,rerank=400,threads=1) as ctx:
                        ctx.residual_io(batch_cells=64,overlap=True,direct=True)
                        memory_sample('context_open',run,mode,nprobe)
                        for qi in rng.permutation(len(q)):
                            for fd in fds:os.posix_fadvise(fd,0,0,os.POSIX_FADV_DONTNEED)
                            before=ios();t=time.perf_counter();ids,scores,stats=ctx.search(q[qi])
                            ms=(time.perf_counter()-t)*1000;after=ios();key=(nprobe,int(qi))
                            if run==0:reference[key]=(ids.copy(),scores.copy(),stats['entries'])
                            else:
                                want=reference[key];np.testing.assert_array_equal(ids,want[0]);np.testing.assert_array_equal(scores,want[1])
                                assert stats['entries']==want[2]
                            if mode=='ram':assert stats['live']['code_reads']==0 and stats['residual_cache']['cells']>0
                            else:assert stats['live']['direct_reads']==stats['live']['code_reads']>0
                            row=dict(run=run,mode=mode,nprobe=nprobe,query=int(qi),ms=ms,stats=stats,
                                physical_read_bytes=after['read_bytes']-before['read_bytes'],
                                recall=len(set(map(int,ids))&set(map(int,truth[qi])))/10)
                            raw.write(json.dumps(row)+'\n');rows.append(row)
                            if len(rows)%16==0:memory_sample('queries',run,mode,nprobe)
                            if len(rows)%64==0:
                                raw.flush();atom('progress.json',dict(phase='queries',completed=len(rows),run=run,mode=mode,nprobe=nprobe))
                phase.update(memory_current_after=(cg/'memory.current').read_text().strip(),
                    rss_after=Path('/proc/self/status').read_text().split('VmRSS:')[1].splitlines()[0].strip())
                memory_sample('phase_end',run,mode)
                phases.append(phase)
                assert index.count==a.expected_count and index.fission_stats['cells']==topology['cells']
                assert index.fission_stats['pending_cells']==0 and index.fission_stats['preparing']==0
    finally:
        for fd in fds:os.close(fd)
results=[]
for mode in ('nvme','ram'):
    for nprobe in a.nprobe:
        selected=[r for r in rows if r['mode']==mode and r['nprobe']==nprobe]
        results.append(dict(mode=mode,nprobe=nprobe,rerank=400,queries=len(selected),
            recall_at_10=float(np.mean([r['recall'] for r in selected])),
            **{f'p{v}_ms':float(np.percentile([r['ms'] for r in selected],v)) for v in (50,95,99)},
            mean_read_bytes=float(np.mean([r['physical_read_bytes'] for r in selected])),
            mean_entries=float(np.mean([r['stats']['entries'] for r in selected])),
            mean_live={k:float(np.mean([r['stats']['live'][k] for r in selected])) for k in selected[0]['stats']['live']}))
report=dict(phase='complete',results=results,identical_ids_scores_entries=True,open_seconds=open_seconds,
    loads=loads,phases=phases,estimate=estimate,topology=topology,memory_samples=memory_samples,
    memory_sampling='RSS and cgroup snapshots every 16 queries and at phase boundaries; memory.peak is the full-run cgroup peak',
    concurrency_guard='No other Python bench_ process at opening, phase boundaries and every 16 queries; abort on detection',
    native_library_sha256=checksum(Path(_lib._name).resolve()),query_sha256=checksum(a.queries),truth_sha256=checksum(a.truth),
    maxrss_bytes=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024,
    resources={name:(cg/name).read_text().strip() for name in ('memory.max','memory.peak','memory.events','memory.swap.max','memory.stat','cpu.stat','io.stat') if (cg/name).exists()},
    protocol='ABBA NVMe/RAM/RAM/NVMe; same index and queries, per-query fadvise, 64 overlapping direct code reads, '
             '400 buffered journal reranks, 1 search thread, no ingestion, heap cache shared by index. '
             'Open and preload times excluded from latency and reported separately. Device caches not flushed. '
             'All modes use the same cgroup cap, which differs from the old 1GB baseline.')
atom('report.json',report);atom('progress.json',dict(phase='complete'));print(json.dumps(report,indent=2))
