#!/usr/bin/env python3
"""Same-snapshot lexical BMW/FTS5 measurements with explicit censored deadlines."""
import os
os.environ.update(OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1')
import argparse
import hashlib
import json
import math
from pathlib import Path
import random
import resource
import sqlite3
import statistics
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT/'scripts'))
from fissiondb import TextIndex

BACKENDS = ('fts5', 'block-max-wand', 'block-max-wand-native')
ACTUAL = {'fts5': 'sqlite-fts5-bm25', 'block-max-wand': 'block-max-wand',
          'block-max-wand-native': 'block-max-wand-native'}
MEMORY_LIMIT = 128*1024**2
CACHE_BYTES = 32*1024**2


def digest(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda:f.read(1024*1024),b''): h.update(block)
    return h.hexdigest()


def save(path, data):
    temporary=path.with_suffix(path.suffix+'.tmp')
    temporary.write_text(json.dumps(data,indent=2)+'\n');temporary.replace(path)


def exclusive(path,data):
    with path.open('x') as f:json.dump(data,f,indent=2);f.write('\n')


def identity(path):
    s=Path(path).stat()
    return dict(device=s.st_dev,inode=s.st_ino,size=s.st_size,mtime_ns=s.st_mtime_ns)


def resources():
    result=dict(maxrss_bytes=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024)
    status=Path('/proc/self/status').read_text()
    result['rss_bytes']=int(status.split('VmRSS:')[1].split()[0])*1024
    group=next(line.split('::',1)[1] for line in Path('/proc/self/cgroup').read_text().splitlines() if line.startswith('0::'))
    directory=Path('/sys/fs/cgroup')/group.lstrip('/')
    for name in ('memory.current','memory.peak','memory.max','memory.swap.max','memory.events','memory.stat'):
        result[name]=(directory/name).read_text().strip()
    return result


def check_resources():
    result=resources();events=dict(line.split() for line in result['memory.events'].splitlines())
    if (int(result['memory.max'])!=MEMORY_LIMIT or result['memory.swap.max']!='0'
            or int(result['memory.peak'])>MEMORY_LIMIT or int(events['oom']) or int(events['oom_kill'])):
        raise RuntimeError('Benchmark requires exactly128MiB, zero swap and no OOM')
    return result


def io_bytes():
    return int(dict(line.split(':',1) for line in Path('/proc/self/io').read_text().splitlines())['read_bytes'])


def normalize_where(where):
    # Historical JSON reports serialize the legacy ('range', lo, hi) tuple as
    # a list. Without this conversion it would mean equality alternatives.
    return None if where is None else {k:tuple(v) if isinstance(v,list) and len(v)==3 and v[0]=='range' else v for k,v in where.items()}


def load_panel(path,kind,count):
    raw=json.loads(path.read_text())
    source=raw.get('panel') if kind=='pilot' else raw.get('queries')
    if not isinstance(source,list):raise ValueError('Panel has no query list')
    result=[]
    for i,row in enumerate(source):
        if kind!='pilot' and row.get('split')!='validation':continue
        item={k:row[k] for k in ('id','text','kind','where','split') if k in row}
        item['key']=str(i) if kind=='pilot' else str(row['id'])
        item.setdefault('split','historical_pilot');item.setdefault('kind','real_query')
        if not isinstance(item['text'],str) or not item['text']:raise ValueError('Invalid query text')
        result.append(item)
    if count is not None:
        if count<1 or count>len(result):raise ValueError('Insufficient query panel')
        result=result[:count]
    if not result or len({r['key'] for r in result})!=len(result):raise ValueError('Empty or duplicate query panel')
    return result


def evict(index,descriptor):
    started=time.perf_counter()
    for connection in index._connections:connection.execute('PRAGMA shrink_memory')
    os.posix_fadvise(descriptor,0,0,os.POSIX_FADV_DONTNEED)
    return (time.perf_counter()-started)*1000


def measured(index,query,backend,top_k,timeout):
    """Time public search(), including lease, parsing, normalization and scoring.

    A timer can interrupt native SQLite work, while the progress handler also
    terminates long SQL statements. Cleanup is outside reported call latency.
    A timeout may abort the SQLite transaction; TextIndex's rollback error must
    not disguise the already-signalled timeout as a successful empty result.
    """
    expired=threading.Event();deadline=time.monotonic()+timeout
    def progress():
        if time.monotonic()>=deadline:expired.set();return 1
        return 0
    def interrupt():
        expired.set()
        for connection in index._connections:connection.interrupt()
    for connection in index._connections:connection.set_progress_handler(progress,1000)
    timer=threading.Timer(timeout,interrupt);timer.daemon=True
    where=normalize_where(query.get('where'))
    usage=resource.getrusage(resource.RUSAGE_SELF);physical=io_bytes()
    timer.start();start=time.perf_counter()
    try:
        ids,scores,stats=index.search(query['text'],top_k=top_k,where=where,mode='any',backend=backend)
        elapsed=(time.perf_counter()-start)*1000
        if expired.is_set():
            result=dict(status='timeout',ms=elapsed,error='Deadline fired before successful completion was recorded')
        else:
            if stats['backend']!=ACTUAL[backend]:raise RuntimeError('Forced backend silently changed')
            result=dict(status='ok',ms=elapsed,ids=ids,scores=scores,stats=stats)
    except BaseException as error:
        elapsed=(time.perf_counter()-start)*1000
        result=dict(status='timeout' if expired.is_set() else 'error',ms=elapsed,
                    error=type(error).__name__+': '+str(error))
    finally:
        timer.cancel();timer.join()
        for connection in index._connections:
            connection.set_progress_handler(None,0)
            if connection.in_transaction:connection.execute('ROLLBACK')
    after=resource.getrusage(resource.RUSAGE_SELF)
    result.update(user_cpu_ms=(after.ru_utime-usage.ru_utime)*1000,
                  system_cpu_ms=(after.ru_stime-usage.ru_stime)*1000,
                  physical_read_bytes=io_bytes()-physical,deadline_ms=timeout*1000,
                  resources=check_resources())
    return result


def percentile(values,fraction):
    if not values:return None
    values=sorted(values);at=(len(values)-1)*fraction;low=int(at);high=min(low+1,len(values)-1)
    return values[low]+(values[high]-values[low])*(at-low)


def aggregate(rows):
    completed=[r for r in rows if r['status']=='ok'];latencies=[r['ms'] for r in completed]
    censored=sum(r['status']=='timeout' for r in rows)
    return dict(measurements=len(rows),completed=len(completed),timeouts=censored,
        errors=sum(r['status']=='error' for r in rows),
        p50_ms=statistics.median(latencies) if latencies and not censored else None,
        p95_ms=percentile(latencies,.95) if not censored else None,
        completed_p50_ms=statistics.median(latencies) if latencies else None,
        completed_p95_ms=percentile(latencies,.95),
        mean_physical_read_bytes=statistics.mean(r['physical_read_bytes'] for r in completed) if completed else None,
        mean_user_cpu_ms=statistics.mean(r['user_cpu_ms'] for r in completed) if completed else None,
        mean_system_cpu_ms=statistics.mean(r['system_cpu_ms'] for r in completed) if completed else None)


def run(args):
    if args.timeout<=0 or args.timeout>300:raise ValueError('Invalid timeout')
    before=check_resources();os.sched_setaffinity(0,{args.cpu})
    path=args.output/(args.name+'.jsonl');report_path=path.with_suffix('.json')
    if path.exists() or report_path.exists():raise FileExistsError(path)
    source=identity(args.database);library_hash=digest(args.library);panel_hash=digest(args.panel)
    wal=Path(str(args.database)+'-wal')
    if wal.exists() and wal.stat().st_size:raise RuntimeError('Private benchmark database must have an empty WAL')
    panel=load_panel(args.panel,args.kind,args.count)
    random.Random(args.order_seed).shuffle(panel)
    schedule=[]
    if args.kind=='pilot':
        for top_k in (10,100):
            for i,query in enumerate(panel):
                shift=(i+(top_k==100))%3
                for backend in BACKENDS[shift:]+BACKENDS[:shift]:schedule.append((query,backend,top_k))
    else:
        if args.backend not in ('fts5','block-max-wand-native'):raise ValueError('Validation compares FTS5 and native BMW')
        schedule=[(query,args.backend,100) for query in panel]
    # The preceding worker (or corpus preparation) may own cached file pages
    # in another cgroup. Evict the private database before opening any SQLite
    # connection so this worker must fault its own pages under MemoryMax.
    descriptor=os.open(args.database,os.O_RDONLY)
    initial_eviction=time.perf_counter()
    try:
        os.posix_fadvise(descriptor,0,0,os.POSIX_FADV_DONTNEED)
    finally:
        os.close(descriptor)
    initial_eviction=(time.perf_counter()-initial_eviction)*1000
    after_initial_eviction=check_resources()
    opening=time.perf_counter();index=TextIndex(args.database,cache_bytes=CACHE_BYTES,readers=4,native_library=args.library)
    opening=time.perf_counter()-opening;rows=[];descriptor=os.open(args.database,os.O_RDONLY)
    try:
        stats=index.stats()
        if stats['documents']!=args.expected_documents or stats['generation']!=args.expected_generation or not stats['block_max_wand']:
            raise RuntimeError('Wrong document/generation/projection snapshot')
        sqlite_source=index._writer.execute('SELECT sqlite_source_id()').fetchone()[0]
        warmup=time.perf_counter()
        # Rotate through every connection and backend before measuring query
        # normalization/profile startup; no validation query is used to warm up.
        for _ in range(4):
            for backend in BACKENDS:
                index.search('fissionbmwwarmupabsentzzzzzz',backend=backend)
        warmup=time.perf_counter()-warmup;after_open=check_resources()
        with path.open('x') as out:
            for ordinal,(query,backend,top_k) in enumerate(schedule):
                eviction=evict(index,descriptor) if args.regime=='evicted' else 0.0
                result=measured(index,query,backend,top_k,args.timeout)
                row=dict(query=query,backend=backend,top_k=top_k,regime=args.regime,
                         ordinal=ordinal,eviction_ms=eviction,**result)
                out.write(json.dumps(row)+'\n');out.flush();rows.append(row)
                save(args.output/('progress-'+args.name+'.json'),dict(state='running',done=ordinal+1,total=len(schedule),
                    query=query['key'],backend=backend,status=row['status'],ms=row['ms']))
        after_query=check_resources();final_stats=index.stats()
        if final_stats['generation']!=stats['generation'] or final_stats['documents']!=stats['documents']:
            raise RuntimeError('Text snapshot changed')
    finally:
        os.close(descriptor);index.close()
    if identity(args.database)!=source or digest(args.library)!=library_hash or digest(args.panel)!=panel_hash:
        raise RuntimeError('Frozen source changed')
    if wal.exists() and wal.stat().st_size:raise RuntimeError('A benchmark wrote to the database')
    report=dict(configuration={k:str(v) if isinstance(v,Path) else v for k,v in vars(args).items()},
        database=source,library_sha256=library_hash,panel_sha256=panel_hash,
        source_unchanged=True,sqlite_source=sqlite_source,text_stats=stats,
        opening_seconds=opening,warmup_seconds=warmup,before_open=before,after_open=after_open,
        initial_eviction_ms=initial_eviction,after_initial_eviction=after_initial_eviction,
        initial_eviction_before_open=True,
        after_query=after_query,after_close=check_resources(),affinity=sorted(os.sched_getaffinity(0)),
        result=aggregate(rows),notes=['Public TextIndex.search wall time includes lease, metadata compilation, normalization and scoring.',
        'Opening, arithmetic/setup warmup, deadline setup and optional eviction are excluded.',
        'Retained means caches are not deliberately evicted; it does not mean the whole database is warm.',
        'Every worker first calls POSIX_FADV_DONTNEED before opening SQLite, so retained-cache runs do not inherit file pages charged to a preceding cgroup.',
        'Eviction is PRAGMA shrink_memory on all connections and POSIX_FADV_DONTNEED on this private database; device caches are not flushed.',
        'Timeouts are censored and never count as exact matches; completed-only statistics are labelled separately.'])
    exclusive(report_path,report)
    save(args.output/('progress-'+args.name+'.json'),dict(state='complete',done=len(rows),result=report['result']))
    print(json.dumps(dict(name=args.name,**report['result'])),flush=True)


def summarize(directory,names):
    directory=Path(directory);rows=[];reports={};failures=[];identity_ref=None;panels={}
    if len(set(names))!=len(names):failures.append('Duplicate run names')
    for name in names:
        report=json.loads((directory/(name+'.json')).read_text());reports[name]=report
        cfg=report['configuration'];current=(report['database'],report['library_sha256'])
        if identity_ref is None:identity_ref=current
        if current!=identity_ref or not report['source_unchanged']:failures.append(name+': source mismatch')
        if panels.setdefault(cfg['kind'],report['panel_sha256'])!=report['panel_sha256']:
            failures.append(name+': panel changed')
        if report['affinity']!=[cfg['cpu']]:failures.append(name+': wrong affinity')
        if not report.get('initial_eviction_before_open'):
            failures.append(name+': missing initial cache eviction before opening')
        for stage in ('before_open','after_initial_eviction','after_open','after_query','after_close'):
            memory=report[stage];events=dict(v.split() for v in memory['memory.events'].splitlines())
            if int(memory['memory.max'])!=MEMORY_LIMIT or int(memory['memory.peak'])>MEMORY_LIMIT or memory['memory.swap.max']!='0' or int(events['oom']) or int(events['oom_kill']):failures.append(name+': memory limit failure')
        data=[json.loads(line) for line in (directory/(name+'.jsonl')).read_text().splitlines()]
        panel_path=Path(cfg['panel'])
        if not panel_path.exists():panel_path=directory/panel_path.name
        if digest(panel_path)!=report['panel_sha256']:failures.append(name+': archived panel differs')
        panel=load_panel(panel_path,cfg['kind'],cfg['count']);random.Random(cfg['order_seed']).shuffle(panel)
        expected=[]
        if cfg['kind']=='pilot':
            for top_k in (10,100):
                for i,query in enumerate(panel):
                    shift=(i+(top_k==100))%3
                    expected.extend((query,b,top_k) for b in BACKENDS[shift:]+BACKENDS[:shift])
        else:expected=[(q,cfg['backend'],100) for q in panel]
        if len(data)!=len(expected):failures.append(name+': wrong scheduled count')
        for ordinal,row in enumerate(data):
            if ordinal>=len(expected) or (row['query'],row['backend'],row['top_k'])!=expected[ordinal] or row['ordinal']!=ordinal or row['regime']!=cfg['regime']:
                failures.append(name+': query/order/configuration differs')
            if row['status'] not in ('ok','timeout','error') or not math.isfinite(row['ms']) or row['ms']<0:failures.append(name+': invalid status/time')
            if row['status']=='error':failures.append(name+': '+row['error'])
            if row['status']=='ok':
                if len(row['ids'])!=len(row['scores']) or len(row['ids'])>row['top_k'] or len(set(row['ids']))!=len(row['ids']) or any(not math.isfinite(v) for v in row['scores']):failures.append(name+': invalid result')
                if row['stats']['backend']!=ACTUAL[row['backend']]:failures.append(name+': wrong backend')
                if row['stats']['generation']!=cfg['expected_generation']:failures.append(name+': wrong generation')
            rows.append(dict(row,run=name,kind=cfg['kind']))
        if len(data)!=report['result']['measurements']:failures.append(name+': missing measurements')
    def key(row):return (row['kind'],row['query']['key'],row['top_k'],json.dumps(row['query'].get('where'),sort_keys=True))
    references={};truth={};repeats={};comparisons=0;unverified=0
    for row in rows:
        if row['status']=='ok' and row['backend']=='fts5':
            old=references.setdefault(key(row),row)
            if (old['ids'],old['scores'])!=(row['ids'],row['scores']):failures.append(row['run']+': nonrepeatable FTS5 oracle')
            if row['kind']=='validation':truth[row['query']['key']]=dict(query=row['query'],ids=row['ids'],scores=row['scores'])
    for row in rows:
        if row['status']=='ok':
            old=repeats.setdefault((row['backend'],*key(row)),row)
            if (old['ids'],old['scores'])!=(row['ids'],row['scores']):failures.append(row['run']+': nonrepeatable result')
        if row['backend']=='fts5':continue
        oracle=references.get(key(row))
        if row['status']!='ok' or oracle is None:unverified+=1;continue
        comparisons+=1
        if (row['ids'],row['scores'])!=(oracle['ids'],oracle['scores']):failures.append(row['run']+': BM25 output differs from FTS5 for '+row['query']['key'])
    groups={}
    for row in rows:groups.setdefault((row['kind'],row['regime'],row['backend'],row['top_k']),[]).append(row)
    tables=[]
    for setting,group in sorted(groups.items()):
        relevant=[reports[n] for n in {r['run'] for r in group}]
        tables.append(dict(kind=setting[0],regime=setting[1],backend=setting[2],top_k=setting[3],
            distinct_queries=len({r['query']['key'] for r in group}),**aggregate(group),
            query_rss_max=max(r['resources']['rss_bytes'] for r in group),
            rss_peak=max(r['after_close']['maxrss_bytes'] for r in relevant),
            cgroup_peak=max(int(r['after_close']['memory.peak']) for r in relevant)))
    timeouts=sum(r['status']=='timeout' for r in rows)
    result=dict(verified=not failures and not unverified and not timeouts,completed_comparisons_exact=not failures,
        failures=failures,comparisons=comparisons,unverified=unverified,searches=len(rows),
        timeouts=timeouts,results=tables,
        notes=['No timeout is treated as a match. FTS5 is an exact lexical-ranking reference, not semantic relevance GT.',
               'Comparison includes ranked IDs and exact float64 scores. RRF quality and dense-vector recall are separate.'])
    expected_queries={r['query']['key'] for r in rows if r['kind']=='validation'}
    return result,dict(kind='Exact FTS5 BM25 top100 on fixed text snapshot',database=identity_ref[0] if identity_ref else None,
        query_count=len(truth),expected_queries=len(expected_queries),missing_queries=sorted(expected_queries-set(truth)),
        queries=[truth[k] for k in sorted(truth)],source_runs=names)


def main():
    parser=argparse.ArgumentParser(description=__doc__);sub=parser.add_subparsers(dest='action',required=True)
    p=sub.add_parser('run');p.add_argument('--database',type=Path,required=True);p.add_argument('--library',type=Path,required=True)
    p.add_argument('--panel',type=Path,required=True);p.add_argument('--output',type=Path,required=True);p.add_argument('--name',required=True)
    p.add_argument('--kind',choices=['pilot','validation'],required=True);p.add_argument('--backend',choices=BACKENDS,default='block-max-wand-native')
    p.add_argument('--regime',choices=['retained','evicted'],default='retained');p.add_argument('--count',type=int)
    p.add_argument('--timeout',type=float,default=20);p.add_argument('--cpu',type=int,default=17);p.add_argument('--order-seed',type=int,default=221126)
    p.add_argument('--expected-documents',type=int,default=1000000);p.add_argument('--expected-generation',type=int,default=3911)
    s=sub.add_parser('summary');s.add_argument('--output',type=Path,required=True);s.add_argument('--names',nargs='+',required=True)
    args=parser.parse_args()
    if args.action=='run':run(args)
    else:
        result,truth=summarize(args.output,args.names);exclusive(args.output/'summary.json',result);exclusive(args.output/'lexical-ground-truth.json',truth)


if __name__=='__main__':main()
