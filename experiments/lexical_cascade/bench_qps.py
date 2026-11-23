#!/usr/bin/env python3
"""Bounded closed-loop QPS of the published1M hybrid corpus, not1/median.

prepare freezes inputs/sources/configuration; run launches one resource-capped
service per pass; worker executes existing native code without rebuilding data.
The generic closed_loop() helper also supports a vector-only callback.
"""
import os
os.environ.update(OPENBLAS_NUM_THREADS='1',OMP_NUM_THREADS='1')
import argparse
import fcntl
from concurrent.futures import Future
import hashlib
import json
from pathlib import Path
import queue
import resource
import sqlite3
import statistics
import subprocess
import sys
import threading
import time

HERE=Path(__file__).resolve().parent
ROOT=HERE.parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
sys.path.insert(0,str(HERE.parent/'residual_cascade'))
import bench_live_hybrid as L
import measure_filtered as M

CASES=('unfiltered','date1','cat_and_date')
CPUS=(17,18,16,19)
KIND='Measured closed-loop published hybrid QPS'


def distribution(values):return L.distribution(values)
def plain(value):return L.plain(value)
def rows(path):return L.read_rows(path)
def write(path,value):M.save(path,plain(value),exclusive=True)


def cpu_info(cpus):
    result={}
    for cpu in cpus:
        root=Path('/sys/devices/system/cpu')/('cpu'+str(cpu));item={}
        for name in ('regs/identification/midr_el1','cpufreq/cpuinfo_max_freq','topology/core_cpus_list','topology/physical_package_id','cpu_capacity'):
            path=root/name
            if path.exists():item[name]=path.read_text().strip()
        result[str(cpu)]=item
    signatures={(item.get('regs/identification/midr_el1'),item.get('cpufreq/cpuinfo_max_freq')) for item in result.values()}
    if len(signatures)!=1 or next(iter(signatures))==(None,None):raise ValueError('Workers require verified homogeneous CPUs')
    siblings=[item.get('topology/core_cpus_list') for item in result.values()]
    if len(set(siblings))!=len(cpus):raise ValueError('Worker CPUs must be separate physical cores')
    return result


def resource_snapshot():
    group=next(line.split('::',1)[1] for line in Path('/proc/self/cgroup').read_text().splitlines() if line.startswith('0::'))
    directory=Path('/sys/fs/cgroup')/group.lstrip('/')
    result=dict(at_ns=time.monotonic_ns(),cpu_affinity=sorted(os.sched_getaffinity(0)),maxrss_bytes=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024)
    status=Path('/proc/self/status').read_text();result['rss_bytes']=int(status.split('VmRSS:')[1].split()[0])*1024
    for name in ('memory.current','memory.peak','memory.max','memory.swap.current','memory.swap.max','memory.events','memory.stat','memory.pressure','cpu.stat','cpu.pressure','io.stat','io.pressure'):
        path=directory/name
        if path.exists():result[name]=path.read_text().strip()
    smaps={}
    for line in Path('/proc/self/smaps_rollup').read_text().splitlines():
        key,_,value=line.partition(':')
        if key in ('Rss','Pss','Pss_Anon','Pss_File','Pss_Shmem','Private_Clean','Private_Dirty','Shared_Clean','Shared_Dirty'):
            smaps[key+'_bytes']=int(value.split()[0])*1024
    result['smaps_rollup']=smaps
    result['process_io']=L.io_all()
    usage=resource.getrusage(resource.RUSAGE_SELF)
    result['process_cpu_seconds']=dict(user=usage.ru_utime,system=usage.ru_stime)
    return result


def check_resources(snapshot,limit):
    events=dict(line.split() for line in snapshot['memory.events'].splitlines())
    actual=int(snapshot['memory.max'])
    if (not limit-4095<=actual<=limit or int(snapshot['memory.peak'])>actual or snapshot['memory.swap.max']!='0'
            or int(snapshot['memory.swap.current']) or int(events['oom']) or int(events['oom_kill'])):
        raise RuntimeError('Memory/swap/OOM budget violated')


def closed_loop(call,requests,*,workers,cpus,clients=None,seconds=None,count=None,on_result=None,pin=True,stop_event=None):
    """Reusable synchronous service callback with a bounded closed-loop queue.

    call(request,worker_index) returns serializable result payload. Exactly
    `clients` requests may be outstanding, and the dispatch queue holds at most
    `workers`. Worker threads are pinned; clients/controller share the first
    worker CPU, so there is no extra unreported load-generation core.
    Times include dispatch wait, service call and return scheduling separately.
    At deadline no new requests are issued. All in-flight requests drain and
    remain in latency statistics; window QPS counts only successful completions
    received before deadline. Never infer throughput from latency percentiles.
    """
    clients=workers if clients is None else clients
    if not 1<=workers<=16 or not 1<=clients<=32 or len(cpus)!=workers or not requests:raise ValueError('Invalid bounded worker/client/request configuration')
    if (seconds is None)==(count is None):raise ValueError('Specify exactly one duration or request count')
    if seconds is not None and not 0<seconds<=3600:raise ValueError('Duration outside bounded range')
    if count is not None and not 1<=count<=10000:raise ValueError('Request count outside bounded range')
    jobs=queue.Queue(maxsize=workers);results=queue.Queue(maxsize=max(4,2*clients));errors=[];records=[]
    stop=stop_event if stop_event is not None else threading.Event();serial_lock=threading.Lock();counter=0
    ready=[threading.Event() for _ in range(workers)]
    start_holder={}
    def release_clients():
        now=time.monotonic_ns();start_holder.update(start_ns=now,deadline_ns=now+int(seconds*1e9) if seconds is not None else None)
    gate=threading.Barrier(clients+1,action=release_clients)
    def worker(index):
        try:
            if pin:os.sched_setaffinity(0,{cpus[index]})
        except BaseException as error:errors.append(repr(error));stop.set();ready[index].set();return
        ready[index].set()
        while True:
            job=jobs.get()
            if job is None:return
            future,ordinal,request,submitted=job
            began=time.monotonic_ns()
            try:
                value=call(request,index);ended=time.monotonic_ns()
                future.set_result(dict(ordinal=ordinal,worker=index,request=request,submitted_ns=submitted,
                    service_started_ns=began,service_finished_ns=ended,status='ok',value=value))
            except BaseException as error:
                ended=time.monotonic_ns();stop.set()
                future.set_result(dict(ordinal=ordinal,worker=index,request=request,submitted_ns=submitted,
                    service_started_ns=began,service_finished_ns=ended,status='error',error=repr(error)))
    def client(index):
        nonlocal counter
        try:
            if pin:os.sched_setaffinity(0,{cpus[0]})
            gate.wait()
        except BaseException as error:errors.append(repr(error));stop.set();gate.abort();return
        while not stop.is_set():
            with serial_lock:
                if ((count is not None and counter>=count) or (seconds is not None and time.monotonic_ns()>=start_holder['deadline_ns'])):return
                ordinal=counter;counter+=1
            request=requests[ordinal%len(requests)];submitted=time.monotonic_ns();future=Future()
            jobs.put((future,ordinal,request,submitted));row=future.result();received=time.monotonic_ns()
            row.update(client=index,received_ns=received,queue_ms=(row['service_started_ns']-submitted)/1e6,
                execution_ms=(row['service_finished_ns']-row['service_started_ns'])/1e6,
                return_ms=(received-row['service_finished_ns'])/1e6,end_to_end_ms=(received-submitted)/1e6)
            row['completed_in_window']=seconds is None or received<=start_holder['deadline_ns']
            results.put(row)
    workers_t=[threading.Thread(target=worker,args=(i,),name='qps-worker-'+str(i)) for i in range(workers)]
    clients_t=[threading.Thread(target=client,args=(i,),name='qps-client-'+str(i)) for i in range(clients)]
    def writer():
        if pin:os.sched_setaffinity(0,{cpus[0]})
        while True:
            row=results.get()
            if row is None:return
            try:
                if on_result:on_result(row)
                if row['status']!='ok':errors.append(row['error']);stop.set()
            except BaseException as error:
                row['status']='validation-error';row['error']=repr(error);errors.append(repr(error));stop.set()
            finally:
                # Retain small timing records only, not full result/embeddings.
                records.append({k:v for k,v in row.items() if k not in ('request','value')})
    writer_t=threading.Thread(target=writer,name='qps-result-writer')
    for thread in workers_t:thread.start()
    for event in ready:
        if not event.wait(10):errors.append('Worker affinity initialization timed out');stop.set()
    if errors:
        for thread in workers_t:
            if thread.is_alive():jobs.put(None)
        for thread in workers_t:thread.join()
        raise RuntimeError(errors)
    for thread in [writer_t]+clients_t:thread.start()
    try:gate.wait()
    except threading.BrokenBarrierError:stop.set()
    start=start_holder.get('start_ns',time.monotonic_ns())
    for thread in clients_t:thread.join()
    drained=time.monotonic_ns()
    for _ in workers_t:jobs.put(None)
    for thread in workers_t:thread.join()
    results.put(None);writer_t.join()
    if stop.is_set() and not errors:errors.append('Measurement cancelled by external resource monitor')
    completed=sum(row['status']=='ok' and row['completed_in_window'] for row in records)
    window_seconds=seconds if seconds is not None else (drained-start)/1e9
    return dict(verified=not errors,errors=errors,workers=workers,clients=clients,queue_capacity=workers,cpus=list(cpus),
        started_ns=start,deadline_ns=start_holder.get('deadline_ns'),drained_ns=drained,window_seconds=window_seconds,
        drained_seconds=(drained-start)/1e9,requests_started=counter,requests_completed=len(records),
        successful_completions_in_window=completed,window_qps=completed/window_seconds,
        total_success_qps_including_drain=sum(row['status']=='ok' for row in records)/((drained-start)/1e9),
        latency={key:distribution(row[key] for row in records) for key in ('queue_ms','execution_ms','return_ms','end_to_end_ms')})


def logical_snapshot(database):
    c=sqlite3.connect(Path(database).as_uri()+'?mode=ro',uri=True,isolation_level=None)
    try:
        c.execute('BEGIN');c.execute('PRAGMA cache_size=-8192')
        state=dict(zip([r[1] for r in c.execute('PRAGMA table_info(live_state)')],c.execute('SELECT * FROM live_state WHERE id=1').fetchone()))
        config=list(c.execute('SELECT key,value FROM config ORDER BY key'))
        counts={table:c.execute('SELECT count(*) FROM '+table).fetchone()[0] for table in ('postings_docsize','live_vectors','live_shadows','live_operations')}
        return plain(dict(state=state,config=config,counts=counts))
    finally:c.close()


def backup_readonly_database(source,target):
    """Copy the logical committed snapshot, including an outstanding source WAL.

    The source is opened read-only and never checkpointed. Bounded SQLite caches
    and256-page steps prevent user-space buffering of the whole corpus. Syncing
    and releasing destination pages every32MiB also bounds dirty page cache.
    """
    source=Path(source).resolve();target=Path(target).resolve()
    if source==target or target.exists():raise FileExistsError('Fresh independent SQLite destination required')
    began=time.perf_counter();src=sqlite3.connect(source.as_uri()+'?mode=ro',uri=True,isolation_level=None)
    dst=None;descriptors=[];last_done=0;copied=0;page_size=0
    try:
        src.execute('PRAGMA query_only=ON');src.execute('PRAGMA cache_size=-32768');src.execute('PRAGMA mmap_size=0')
        src.execute('BEGIN');src.execute('SELECT count(*) FROM sqlite_schema').fetchone()
        page_size=src.execute('PRAGMA page_size').fetchone()[0]
        dst=sqlite3.connect(target,isolation_level=None);dst.execute('PRAGMA cache_size=-16384');dst.execute('PRAGMA mmap_size=0')
        destination=os.open(target,os.O_RDWR);descriptors.append(destination)
        for path in (source,Path(str(source)+'-wal')):
            if path.exists():descriptors.append(os.open(path,os.O_RDONLY))
        def progress(status,remaining,total):
            nonlocal last_done,copied
            copied=(total-remaining)*page_size
            if copied-last_done>=32*1024**2 or not remaining:
                os.fdatasync(destination)
                for fd in descriptors:os.posix_fadvise(fd,0,0,os.POSIX_FADV_DONTNEED)
                last_done=copied
        src.backup(dst,pages=256,progress=progress,sleep=.001)
        # Persist the same journal mode used by TextIndex before recording hash.
        dst.execute('PRAGMA journal_mode=WAL').fetchone();checkpoint=dst.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        if checkpoint[0]:raise RuntimeError('Private backup checkpoint remained busy')
    finally:
        if dst is not None:dst.close()
        src.close()
        for fd in descriptors:os.close(fd)
    L.B.no_wal(target)
    return dict(source=str(source),database=str(target),seconds=time.perf_counter()-began,bytes=copied,page_size=page_size,
        pages_per_step=256,source_mode='ro',source_checkpointed=False,sqlite_cache_bytes=(32768+16384)*1024,
        dirty_page_release_bytes=32*1024**2)


def signatures(row,mode):
    stats=row['stats']
    if mode=='hybrid':return dict(ids=row['ids'],scores=row['scores'],lexical_ids=stats['lexical_ids'],lexical_scores=stats['lexical_scores'],
        dense_ids=stats['dense_ids'],dense_scores=stats['dense_scores'],visible_seq=stats['visible_seq'],generation=stats['generation'])
    dense=stats['dense_ids'];top=dense[:10]
    return dict(ids=top,scores=[1.0/(60+i) for i in range(1,len(top)+1)],lexical_ids=[],lexical_scores=[],
        dense_ids=dense,dense_scores=stats['dense_scores'],visible_seq=stats['visible_seq'],generation=stats['generation'])


def sqlite_query_changes(text,before):
    """Readers are mode=ro for main, but their TEMP tokenizer legitimately writes.

    total_changes aggregates MAIN and TEMP. Only the coordinator's writer must
    remain unchanged. Reader deltas stay visible as diagnostics; logical state
    and the final full database hash independently protect persistent content.
    """
    writer=text._writer.total_changes-before[id(text._writer)]
    readers=[c.total_changes-before[id(c)] for c in text._connections if c is not text._writer]
    if writer:raise RuntimeError('QPS issued persistent writer SQL mutations')
    return dict(writer_total_changes_delta=writer,readonly_reader_total_changes_deltas=readers,
                readonly_reader_changes_include_temp_tokenizer=True)


def checked_response(value,reference,mode,epoch):
    actual=signatures(value,'hybrid')
    expected=signatures(reference,mode)
    if actual!=expected:raise RuntimeError('Result IDs/scores/branches/epoch differ from the frozen serial baseline')
    if actual['visible_seq']!=epoch:raise RuntimeError('Published snapshot moved')
    if L.algorithm_counts(value['stats']['vector'])!=L.algorithm_counts(reference['stats']['vector']):
        raise RuntimeError('Native work/IO counts differ from serial baseline')
    return True


def schedule(phase,memory_limit,mode,include_io_overlap=False):
    cases=('unfiltered',) if phase=='pilot' else CASES
    order=(1,4) if phase=='pilot' else (1,2,4,4,2,1)
    result=[]
    for ordinal,sessions in enumerate(order):
        for case in (cases if ordinal%2==0 else tuple(reversed(cases))):
            result.append(dict(name=f'{mode}-{memory_limit}-{ordinal}-{case}-s{sessions}',case=case,mode=mode,
                sessions=sessions,workers=sessions,clients=sessions,cpus=list(CPUS[:sessions]),memory_limit=memory_limit,
                warmup_queries=16,seconds=10 if phase=='pilot' else 30))
    if include_io_overlap:result.append(dict(name=f'{mode}-{memory_limit}-io-overlap-s4-c1',case='unfiltered',mode=mode,
        sessions=4,workers=4,clients=4,cpus=[17]*4,memory_limit=memory_limit,warmup_queries=16,seconds=10))
    return result


def prepare(args):
    import measure_filter_ab as A
    source=args.source_runtime;old=json.loads((source/'plan.json').read_text())
    summary=json.loads((source/'summary.json').read_text())
    if not summary['verified'] or json.loads((source/'progress.json').read_text())['state']!='complete_verified':raise ValueError('Completed verified live corpus required')
    source_database=Path(old['database']);before=logical_snapshot(source_database)
    if before['state']['visible_seq']!=6000 or before['state']['accepted_seq']!=6000 or before['state']['pending']:raise ValueError('Expected the quiescent6000-operation published snapshot')
    host=cpu_info(CPUS);args.output.mkdir(parents=True,exist_ok=False)
    database=args.output/'text.db';backup=backup_readonly_database(source_database,database)
    if logical_snapshot(source_database)!=before or logical_snapshot(database)!=before:
        raise RuntimeError('SQLite backup or its source differs from the verified published snapshot')
    backup.update(source_logical_snapshot_unchanged=True,clone_logical_snapshot_equal=True,
                  database_sha256=M.digest(database),database_identity=M.identity(database))
    write(args.output/'backup.json',backup)
    root=args.output/'source';hashes,origins=A.snapshot_tree(root)
    for directory in ('src','experiments/residual_cascade','experiments/page_graph','experiments/ingest_graph'):
        for extension in ('*.c','*.h','*.inc'):
            for path in (ROOT/directory).glob(extension):
                relative=path.relative_to(ROOT);target=root/relative;target.parent.mkdir(parents=True,exist_ok=True)
                import shutil
                shutil.copy2(path,target);hashes[str(relative)]=M.digest(target);origins[str(relative)]=str(path)
    import shutil
    native=args.output/'bmw-native.so';cascade=args.output/'cascade-sessions.so'
    shutil.copy2(old['native_library'],native);shutil.copy2(args.cascade_library,cascade)
    inputs={str(path):M.digest(path) for path in (source/'plan.json',source/'final-0.jsonl',source/'oracle.jsonl',source/'summary.json')}
    plan=dict(kind=KIND,retune=False,source_runtime=str(source),source_database=str(source_database),study=old['study'],database=str(database),split='validation',
        published_epoch=6000,published_generation=3937,logical_state=before,database_sha256=backup['database_sha256'],
        source_root=str(root),frozen_sha256={str(root/k):v for k,v in hashes.items()},source_origins=origins,
        native_library=str(native),cascade_library=str(cascade),selections=old['selections'],
        immutable_sources=old['immutable_sources'],input_sha256=inputs,cpu_info=host,output=str(args.output),
        schedule=schedule(args.phase,args.memory_limit,args.mode,args.io_overlap),phase=args.phase,
        notes=['Quiescent published6000-op private corpus; no writes/ingestion during QPS.',
            'Measured closed-loop capacity of this sparse1M fixture with200k inherited representatives, not a universal throughput or SLA.',
            'Same16warmup queries and fixed budgets per case; first/cold outliers retained.',
            'Clients/controller/monitor share first worker CPU; queue and outstanding requests bounded.',
            'Read-only shared immutable native state; private per-session scratch and kernel rings measured with RSS/PSS/cgroup.',
            'Dense mode uses empty lexical query through same live overlay; not pure C static-only search.'])
    plan['frozen_sha256'].update({str(native):M.digest(native),str(cascade):M.digest(cascade)})
    write(args.output/'plan.json',plan);M.save(args.output/'progress.json',dict(state='prepared',passes=len(plan['schedule'])))
    print(json.dumps(dict(plan=str(args.output/'plan.json'),passes=len(plan['schedule']))))


def verify(plan):
    if plan['kind']!=KIND or plan['retune'] is not False:raise ValueError('Wrong QPS plan')
    for key in ('frozen_sha256','input_sha256'):
        for path,digest in plan[key].items():
            if M.digest(path)!=digest:raise RuntimeError('Frozen source/input changed: '+path)
    L.B.unchanged(plan['immutable_sources'])


def worker(plan_path,name):
    from fissiondb import TextIndex,LiveHybridIndex
    from hybrid_api import StaticCascadeQuery
    from bench_date_index import initial_eviction
    plan_hash=M.digest(plan_path);plan=json.loads(plan_path.read_text());verify(plan)
    matches=[row for row in plan['schedule'] if row['name']==name]
    if len(matches)!=1:raise ValueError('Pass name must be unique in frozen plan')
    item=matches[0];output=Path(plan['output']);target=output/name;target.mkdir(exist_ok=False)
    os.sched_setaffinity(0,{item['cpus'][0]});cpu_info(sorted(set(item['cpus'])))
    before=resource_snapshot();check_resources(before,item['memory_limit'])
    prep,panel,predicates,_=L.load(plan);case=item['case'];selection=plan['selections'][case]
    reference={(r['case'],r['query_id']):r for r in rows(Path(plan['source_runtime'])/'final-0.jsonl')}
    groundtruth={(r['case'],r['query_id']):r for r in rows(Path(plan['source_runtime'])/'oracle.jsonl')}
    requests=[dict(id=q['id'],vector=q['vector'],text=q['query'],where=predicates[case][q['id']]) for q in panel]
    logical_before=logical_snapshot(plan['database'])
    if logical_before!=plan['logical_state']:raise RuntimeError('Live data changed before measurement')
    eviction=initial_eviction(Path(plan['study']),prep,Path(plan['database']))
    opening=time.perf_counter();text=TextIndex(plan['database'],readers=4,cache_bytes=32*1024**2,
        native_library=Path(plan['native_library']),ordered_fields=prep['ordered_fields'])
    vector=live=None;sampler_stop=threading.Event();samples=[];sampler_thread=None;sampler_errors=[];abort=threading.Event()
    try:
        study=Path(plan['study']);vector=StaticCascadeQuery(Path(plan['cascade_library']),study/'cascade256-subset',study/'base.f16bin',
            expected_text_generation=prep['text_generation'],expected_documents=prep['documents'],
            columns={k:(v['native_path'],v['kind']) for k,v in prep['columns'].items()},
            category_maps={k:v['category_map'] for k,v in prep['columns'].items() if v['kind']=='category'},
            pages=prep['pages'],probes=selection['probes'],pool=16000,rerank=2000)
        live=LiveHybridIndex(text,vector,refresh_interval=60,max_pending=4096,max_batch=256,max_delta_vectors=100000,
            max_shadow_assignments=4194304,start_worker=False,query_sessions=item['sessions'])
        if live.prepare_base():raise RuntimeError('QPS run must reuse existing assignment map')
        open_seconds=time.perf_counter()-opening;descriptors=L.B.direct_descriptors(study)
        allocated=vector.session_memory();baseline_changes={id(c):c.total_changes for c in text._connections}
        after_open=resource_snapshot();check_resources(after_open,item['memory_limit'])
        def call(request,index):
            ids,scores,stats=live.search(request['vector'],request['text'] if item['mode']=='hybrid' else '',**L.options(request['where']))
            return plain(dict(ids=ids,scores=scores,stats=stats))
        def save_result(stream,stage):
            def receive(raw):
                request=raw.pop('request');raw.update(query_id=request['id'],case=case,stage=stage)
                try:
                    if raw['status']=='ok':
                        checked_response(raw['value'],reference[case,request['id']],item['mode'],plan['published_epoch'])
                        truth=groundtruth[case,request['id']]
                        expected=truth['ids'] if item['mode']=='hybrid' else truth['dense_ids'][:10]
                        raw['recall_at_10']=L.B.recall(raw['value']['ids'],expected)
                        raw['engine_session_wait_ms']=raw['value']['stats']['session_wait_ms']
                        raw['execution_excluding_engine_wait_ms']=raw['execution_ms']-raw['engine_session_wait_ms']
                        if raw['execution_excluding_engine_wait_ms']<-.1:raise RuntimeError('Engine wait exceeds complete API call')
                except BaseException as error:
                    raw['status']='validation-error';raw['error']=repr(error);raise
                finally:L.append(stream,raw)
            return receive
        with (target/'resources.jsonl').open('x') as resource_file:
            def sampler():
                try:
                    while not sampler_stop.wait(1):
                        # No SQL/reader lease here: all sessions may be busy.
                        sample=resource_snapshot();check_resources(sample,item['memory_limit'])
                        L.append(resource_file,sample);samples.append(sample)
                except BaseException as error:
                    sampler_errors.append(repr(error));abort.set()
            sampler_thread=threading.Thread(target=sampler,name='qps-resource-monitor');sampler_thread.start()
            with (target/'warmup.jsonl').open('x') as stream:
                warmup=closed_loop(call,requests[:16],workers=item['workers'],clients=item['clients'],cpus=item['cpus'],count=16,on_result=save_result(stream,'warmup'),stop_event=abort)
            if not warmup['verified'] or sampler_errors:raise RuntimeError(warmup['errors']+sampler_errors)
            before_measurement=resource_snapshot();check_resources(before_measurement,item['memory_limit'])
            with (target/'queries.jsonl').open('x') as stream:
                result=closed_loop(call,requests,workers=item['workers'],clients=item['clients'],cpus=item['cpus'],seconds=item['seconds'],on_result=save_result(stream,'measurement'),stop_event=abort)
            after_measurement=resource_snapshot();check_resources(after_measurement,item['memory_limit'])
            sampler_stop.set();sampler_thread.join();sampler_thread=None
            final_sample=resource_snapshot();final_sample['live']=live.stats();L.append(resource_file,final_sample);samples.append(final_sample)
        if not result['verified'] or sampler_errors:raise RuntimeError(result['errors']+sampler_errors)
        after=resource_snapshot();check_resources(after,item['memory_limit'])
        sql_changes=sqlite_query_changes(text,baseline_changes)
        logical_after=logical_snapshot(plan['database'])
        if logical_after!=logical_before:raise RuntimeError('QPS altered published logical state')
        all_states=[before,after_open,before_measurement,after_measurement,after,*samples]
        report=dict(verified=True,configuration=item,result=result,warmup=warmup,
            plan_sha256=plan_hash,source_runtime=plan['source_runtime'],published_epoch=6000,
            opening_seconds=open_seconds,initial_eviction_seconds=eviction,allocation_before_queries=allocated,
            allocation_after_queries=vector.session_memory(),direct_descriptors=descriptors,
            logical_state_unchanged=True,sqlite_writer_total_changes_unchanged=True,sqlite_connection_changes=sql_changes,
            peak_rss_bytes=max(max(s['rss_bytes'],s['maxrss_bytes']) for s in all_states),
            peak_sampled_pss_bytes=max(s['smaps_rollup']['Pss_bytes'] for s in all_states),
            peak_cgroup_bytes=max(int(s['memory.peak']) for s in all_states),
            before_open=before,after_open=after_open,before_measurement=before_measurement,
            after_measurement=after_measurement,after_queries=after,
            notes=['Closed-loop completed requests/time; no inverse-percentile QPS.',
                   'Queue wait includes dispatch/capacity; engine session wait is separately recorded within execution.',
                   'Every issued request remains in latency output, including drain past the window boundary.',
                   'Memory includes harness, Python, filesystem cache and native allocations.'])
        write(target/'report.json',report)
    finally:
        sampler_stop.set()
        if sampler_thread is not None:sampler_thread.join()
        if live is not None:live.close()
        if vector is not None:vector.close()
        text.close()
    verify(plan)
    if M.digest(plan_path)!=plan_hash:raise RuntimeError('QPS plan changed during worker execution')


def run(plan_path):
    from measure_category_speed import idle_snapshot,monitored_run
    plan_hash=M.digest(plan_path);plan=json.loads(plan_path.read_text());verify(plan);output=Path(plan['output']);completed=[];activity=[];snapshots=[]
    lock=(output/'controller.lock').open('a+b');fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    if any((output/item['name']).exists() for item in plan['schedule']):raise FileExistsError('Existing pass evidence; never silently rerun')
    try:
        for item in plan['schedule']:
            if M.digest(plan_path)!=plan_hash:raise RuntimeError('QPS plan changed during campaign')
            verify(plan);snapshots.append(dict(name=item['name'],**idle_snapshot()))
            M.save(output/'progress.json',dict(state='running',name=item['name'],completed=completed))
            root=Path(plan['source_root']);cpus=','.join(map(str,sorted(set(item['cpus']))))
            command=['systemd-run','--user','--wait','--pipe','--collect','--unit=fission-qps-'+M.digest(plan_path)[:8]+'-'+str(len(completed)),
                '-p','MemoryMax='+str(item['memory_limit']),'-p','MemorySwapMax=0','-p','AllowedCPUs='+cpus,'-p','RuntimeMaxSec=1200',
                '--working-directory='+str(root),'/usr/bin/env','PYTHONDONTWRITEBYTECODE=1','OPENBLAS_NUM_THREADS=1','OMP_NUM_THREADS=1',
                '/usr/bin/python3','-u',str(root/'experiments/lexical_cascade/bench_qps.py'),'worker','--plan',str(plan_path),'--name',item['name']]
            monitored_run(command,item['name'],activity);snapshots.append(dict(name=item['name']+'-after',**idle_snapshot()))
            report=json.loads((output/item['name']/'report.json').read_text())
            if (not report['verified'] or report['plan_sha256']!=plan_hash or report['configuration']!=item
                    or M.digest(plan_path)!=plan_hash):raise RuntimeError('Unverified or changed QPS pass/plan')
            completed.append(item['name']);M.save(output/'activity.json',activity)
        verify(plan)
        if M.digest(plan['database'])!=plan['database_sha256']:raise RuntimeError('Private published SQLite bytes changed')
        reports={name:json.loads((output/name/'report.json').read_text()) for name in completed}
        write(output/'summary.json',dict(verified=True,passes=reports,database_unchanged=True,plan_sha256=plan_hash))
        M.save(output/'progress.json',dict(state='complete_verified',completed=completed))
    except BaseException as error:
        M.save(output/'progress.json',dict(state='failed',completed=completed,error=repr(error)));raise
    finally:M.save(output/'activity.json',activity);M.save(output/'snapshots.json',snapshots);lock.close()


def main():
    parser=argparse.ArgumentParser(description=__doc__);sub=parser.add_subparsers(dest='action',required=True)
    p=sub.add_parser('prepare')
    for name in ('source-runtime','output','cascade-library'):p.add_argument('--'+name,type=Path,required=True)
    p.add_argument('--phase',choices=('pilot','validation'),required=True);p.add_argument('--mode',choices=('hybrid','dense'),default='hybrid')
    p.add_argument('--memory-limit',type=int,choices=(1000000000,2000000000),default=1000000000);p.add_argument('--io-overlap',action='store_true')
    p=sub.add_parser('run');p.add_argument('--plan',type=Path,required=True)
    p=sub.add_parser('worker');p.add_argument('--plan',type=Path,required=True);p.add_argument('--name',required=True)
    args=parser.parse_args()
    for name,value in vars(args).items():
        if isinstance(value,Path):setattr(args,name,value.resolve())
    if args.action=='prepare':prepare(args)
    elif args.action=='run':run(args.plan)
    else:
        try:worker(args.plan,args.name)
        except BaseException as error:
            plan=json.loads(args.plan.read_text());M.save(Path(plan['output'])/('failure-'+args.name+'.json'),dict(error=repr(error),resources=resource_snapshot()));raise

if __name__=='__main__':main()
