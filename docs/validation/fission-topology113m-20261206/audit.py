#!/usr/bin/env python3
"""Read-only result audit. Refuses all payload hashing before workers have exited.

No native index is opened and no query is executed. Imported Python sources are
manifested at audit time, explicitly not a retroactive capture of worker imports.
"""
import collections
import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import runpy
import statistics
import subprocess
import sys
import time

HERE=Path(__file__).resolve().parent
ROOT=HERE.parents[2]
OLD=ROOT/'work/fission-delayed-publication-113m-20261206'
CASES=[('cpu1-r1-c1-clean-a2',[5],1,1),('cpu2-r1-c2',[5,6],1,2),
       ('cpu2-r2-c2',[5,6],2,2),('cpu4-r1-c4',[5,6,7,8],1,4),
       ('cpu4-r2-c4',[5,6,7,8],2,4),('cpu4-r4-c4',[5,6,7,8],4,4)]
LIMIT=4_000_000_000


def require(condition,message):
    if not condition:raise ValueError(message)


def read(path):return json.loads(Path(path).read_text())


def sha(path):
    digest=hashlib.sha256()
    with Path(path).open('rb') as f:
        for chunk in iter(lambda:f.read(8*1024*1024),b''):digest.update(chunk)
    return digest.hexdigest()


def identity(path):
    path=Path(path);s=path.stat()
    return dict(path=str(path),device=s.st_dev,inode=s.st_ino,size=s.st_size,
                mtime_ns=s.st_mtime_ns,ctime_ns=s.st_ctime_ns)


def atomic(path,value):
    path=Path(path);temp=path.with_suffix(path.suffix+'.tmp')
    with temp.open('x') as f:
        json.dump(value,f,indent=2,allow_nan=False);f.write('\n');f.flush();os.fsync(f.fileno())
    os.replace(temp,path)
    fd=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY)
    try:os.fsync(fd)
    finally:os.close(fd)


def unit_state(unit):
    properties=('MainPID','ActiveState','SubState','Result','ExecMainStatus','InvocationID','MemoryPeak',
                'MemoryMax','MemorySwapMax','ExecMainStartTimestamp','ExecMainExitTimestamp',
                'ExecMainStartTimestampMonotonic','ExecMainExitTimestampMonotonic')
    command=['systemctl','--user','show',unit]
    for key in properties:command+=['-p',key]
    output=subprocess.check_output(command,text=True)
    return dict(line.split('=',1) for line in output.splitlines() if '=' in line)


def gate():
    # This gate precedes imports of numpy/native bindings and every payload hash.
    state=read(HERE/'grid-state.json')
    require(state.get('status')=='complete' and state.get('completed')==state.get('total')==6,
            'Grid is incomplete; audit and payload hashes are forbidden during measurements')
    listed=subprocess.check_output(['systemctl','--user','list-units','--all','--plain','--no-legend','--no-pager',
                                   'fission-topology113m-*.service'],text=True)
    observed={}
    for line in listed.splitlines():
        name=line.split()[0]
        if name.startswith('fission-topology113m-'):
            item=unit_state(name);require(item.get('MainPID')=='0','Topology process still running: '+name)
            observed[name]=item
    workers={}
    for name,_,_,_ in CASES:
        unit='fission-topology113m-'+name+'-20261206-a1.service'
        item=observed.get(unit) or unit_state(unit)
        require(item.get('MainPID')=='0' and item.get('Result')=='success' and item.get('ExecMainStatus')=='0',
                'Missing successful terminal worker: '+name)
        require(item.get('InvocationID'),'Missing worker invocation identity: '+name)
        require(int(item['MemoryMax'])<=LIMIT and int(item['MemorySwapMax'])==0,'Unit memory limits differ: '+name)
        workers[name]=dict(unit=unit,**item)
    require(len({x['InvocationID'] for x in workers.values()})==6,'Workers reused an invocation/cgroup')
    return state,workers


def same_float(left,right,label):
    require(math.isfinite(float(left)) and math.isfinite(float(right)) and
            math.isclose(float(left),float(right),rel_tol=1e-12,abs_tol=1e-9),label)


def distribution(values):
    values=sorted(values)
    return dict(count=len(values),median=statistics.median(values),p95=values[math.ceil(.95*len(values))-1],maximum=values[-1])


def audit_memory(value,label):
    require(type(value.get('memory.max')) is int and 0<value['memory.max']<=LIMIT,label+': total cgroup cap absent')
    require(value.get('memory.swap.max')==value.get('memory.swap.current')==0,label+': swap enabled/used')
    require(type(value.get('memory.peak')) is int and 0<value['memory.peak']<=LIMIT,label+': peak exceeds 4GB')
    require(type(value.get('rss_peak_bytes')) is int and 0<value['rss_peak_bytes']<=LIMIT,label+': RSS exceeds 4GB')
    events=value.get('memory.events',{})
    require(all(key in events and events[key]==0 for key in ('oom','oom_kill','oom_group_kill')),label+': OOM evidence absent/nonzero')


def source_manifest(workers):
    # Import the runner without executing __main__, with its declared .so. No
    # index is created. Lazy metadata modules are also captured, plus the small
    # package source superset so later source changes remain reviewable.
    config=read(OLD/'runs/steady-a1/config.json')
    os.environ['FISSIONDB_ANCHOR_LIBRARY']=str(OLD/'native-a1/libfission-generation.so')
    runpy.run_path(str(HERE/'run.py'),run_name='topology_audit_import_manifest')
    observed=set()
    for module in list(sys.modules.values()):
        path=getattr(module,'__file__',None)
        if path:
            path=Path(path).resolve()
            if path.suffix=='.py' and path.is_relative_to(ROOT):observed.add(path)
    all_paths=observed|set((ROOT/'scripts/fissiondb').glob('*.py'))|{HERE/'run.py',HERE/'run_grid.py',Path(__file__).resolve()}
    # Comparison to filesystem times is useful evidence, not proof that workers
    # imported these exact bytes: no import manifest existed at measurement time.
    wall_minus_monotonic_ns=time.time_ns()-time.monotonic_ns()
    first_start=min(int(x['ExecMainStartTimestampMonotonic']) for x in workers.values())*1000+wall_minus_monotonic_ns
    entries=[]
    for path in sorted(all_paths):
        before=identity(path);digest=sha(path);require(identity(path)==before,'Python source changed during audit: '+str(path))
        entries.append(dict(path=str(path),sha256=digest,identity=before,
            imported_during_audit=path in observed,
            role='audit_only' if path==Path(__file__).resolve() else ('observed_runner_import' if path in observed else 'source_superset'),
            timestamps_precede_first_worker=max(before['mtime_ns'],before['ctime_ns'])<first_start))
    return dict(capture='after_measurements',not_a_retroactive_worker_import_capture=True,
                timing_comparison='Approximate wall time from current realtime-minus-monotonic offset',files=entries)


def main():
    grid_state,workers=gate()
    if (HERE/'audit.json').exists():raise FileExistsError('audit.json already exists; preserve the completed audit')
    started=time.time_ns()
    result={'status':'running','started_ns':started}
    try:
        import numpy as np
        prepared=read(HERE/'prepared.json');grid=read(HERE/'grid-report.json')
        require(prepared['status']==grid['status']=='complete','Preparation/grid incomplete')
        code_sha=sha(HERE/'run.py')
        require(code_sha==grid['source_sha256'],'Measured runner changed')
        if 'source_sha256' in grid_state:require(code_sha==grid_state['source_sha256'],'Grid state runner SHA differs')
        require(len(grid['cases'])==6,'Wrong number of aggregate cases')
        excluded=read(HERE/'cpu1-r1-c1-concurrency-review.json')
        require(excluded.get('status')=='excluded_conservatively','Unqualified first case exclusion missing')
        config=read(OLD/'runs/steady-a1/config.json')
        require(sha(config['truth'])==prepared['truth_sha256'],'Truth changed')
        require(sha(config['cases'])==prepared['cases_sha256'],'Filter panel changed')
        require(sha(OLD/'native-a1/libfission-generation.so')==prepared['library_sha256'],'Library changed')
        source_checks=[]
        for path,expected in prepared['source_identities'].items():
            observed=identity(path);require(observed==expected,'Source identity changed: '+path)
            source_checks.append(dict(path=path,identity=observed,comparison='identical to preparation'))
        for path,digest in prepared['immutable_small_sha256'].items():
            require(sha(path)==digest,'Immutable index SHA changed: '+path)
            source_checks.append(dict(path=path,sha256=digest,comparison='identical to preparation'))
        # Only after all worker gates: verify metadata content including the
        # shared bank hardlink. This is intentionally outside measured phases.
        writer_tags=HERE/'data/writer/base-tags.bin'
        require(sha(writer_tags)==prepared['metadata_sha256'],'Frozen metadata changed')
        banks=[]
        for i,bank in enumerate(prepared['banks']):
            path=Path(bank['path']);require(sha(path/'generation.seal')==bank['seal_sha256'],'Reader seal changed')
            require(bank['generation']==i+1 and bank['native']['total_count']==113_520_750 and
                    bank['native']['journal_end']==64 and bank['native']['deleted']==bank['native']['requests']==0,
                    'Reader preparation differs')
            files={name:identity(path/name) for name in ('generation.seal','live.log','fission.state','base-tags.bin')}
            require((files['base-tags.bin']['device'],files['base-tags.bin']['inode'])==
                    (writer_tags.stat().st_dev,writer_tags.stat().st_ino),'Unexpected metadata copy/sharing')
            banks.append(dict(generation=bank['generation'],path=str(path),files=files))
        require(len(banks)==4,'Four prepared banks required')
        for filename in ('generation.seal','live.log','fission.state'):
            require(len({(b['files'][filename]['device'],b['files'][filename]['inode']) for b in banks})==4,
                    'Reader banks do not have independent '+filename)
        with np.load(config['truth'],allow_pickle=False) as t:
            truth=t['ids'][0,:,:10].copy()
            validation=list(map(int,np.flatnonzero(t['splits']=='validation')))
            calibration=list(map(int,np.flatnonzero(t['splits']=='calibration')))
        cases=read(config['cases'])['cases'][0]['queries']
        require(len(validation)==64 and len(calibration)==16 and not(set(validation)&set(calibration)),
                'Unexpected calibration/validation panel')
        expected_ids=[cases[i]['query_id'] for i in validation]
        require(len(set(expected_ids))==64,'Duplicate query IDs in validation panel')
        signatures={};table=[];artifacts=[]
        for ordinal_case,(name,cpus,replicas,clients) in enumerate(CASES):
            directory=HERE/name;report=read(directory/'report.json');terminal=read(directory/'terminal-memory.json')
            require(report==grid['cases'][ordinal_case],name+': grid report differs from individual report')
            expected=dict(status='complete',replicas=replicas,clients=clients,contexts=clients,cpus=cpus,
                          corpus_count=113_520_750,dimensions=1024,nprobe=12288,rerank=400,
                          queries=128,distinct_queries=64,code_sha256=code_sha,library_sha256=prepared['library_sha256'])
            for key,value in expected.items():require(report.get(key)==value,name+': wrong '+key)
            raw=(directory/'queries.jsonl').read_bytes();require(raw.endswith(b'\n'),name+': truncated raw tail')
            rows=[json.loads(line) for line in raw.splitlines()]
            require(len(rows)==128 and collections.Counter(r['step'] for r in rows)==collections.Counter(range(128)),
                    name+': missing or duplicate steps')
            require(collections.Counter(r['query_id'] for r in rows)==collections.Counter({q:2 for q in expected_ids}),
                    name+': wrong query multiplicity')
            recalls=[]
            for row in rows:
                step=row['step'];query_ordinal=validation[step%64];qid=cases[query_ordinal]['query_id']
                require(row['query_id']==qid and row['client']==step%clients and row['replica']==step%clients%replicas,
                        name+': query/client/replica mapping differs')
                ids=row['ids'];scores=row['scores']
                require(len(ids)==len(scores)==10 and len(set(ids))==10 and
                        all(type(i) is int and 0<=i<113_520_750 for i in ids) and all(math.isfinite(x) for x in scores),
                        name+': invalid result IDs/scores')
                signature=(ids,scores)
                if qid in signatures:require(signature==signatures[qid],name+': IDs/scores differ between cases/repetitions: '+str(qid))
                else:signatures[qid]=signature
                recall=len(set(ids)&set(map(int,truth[query_ordinal])))/10
                same_float(row['recall'],recall,name+': per-query recall differs');recalls.append(recall)
                require(math.isfinite(row['served_ms']) and row['served_ms']>0,name+': invalid latency')
                mask=row['mask']
                require(mask['owned_bytes']==mask['required_bytes']>0 and mask['budget_fallback_filtered_queries']==0,
                        name+': exact mask unexpectedly fell back')
            calculated=distribution([r['served_ms'] for r in rows])
            for key,value in calculated.items():same_float(report['served_ms'][key],value,name+': latency '+key)
            recall=statistics.mean(recalls);same_float(report['recall'],recall,name+': mean recall differs')
            require(math.isfinite(report['elapsed_seconds']) and report['elapsed_seconds']>0,name+': invalid elapsed time')
            same_float(report['qps'],128/report['elapsed_seconds'],name+': QPS differs')
            for key in ('opening_seconds','eviction_seconds','warmup_seconds'):
                require(math.isfinite(report[key]) and report[key]>=0,name+': invalid excluded timing')
            audit_memory(report['memory'],name+' report');audit_memory(terminal,name+' after close')
            require(terminal['memory.peak']>=report['memory']['memory.peak'] and
                    terminal['rss_peak_bytes']>=report['memory']['rss_peak_bytes'],name+': peak decreased after close')
            peak=int(workers[name]['MemoryPeak']);require(0<peak<=LIMIT,name+': systemd peak exceeds 4GB')
            # systemd's retained peak can lag the worker's final cgroup read by a
            # few pages; keep both observations and report their maximum.
            table.append(dict(name=name,cpus=len(cpus),replicas=replicas,clients=clients,queries=128,
                qps=report['qps'],p95_ms=calculated['p95'],median_ms=calculated['median'],recall=recall,
                rss_peak_bytes=terminal['rss_peak_bytes'],cgroup_peak_bytes=max(peak,terminal['memory.peak']),
                worker_cgroup_peak_bytes=terminal['memory.peak'],systemd_memory_peak_bytes=peak,
                cgroup_limit_bytes=terminal['memory.max'],swap_bytes=0,oom=0))
            for filename in ('queries.jsonl','report.json','terminal-memory.json'):
                path=directory/filename;artifacts.append(dict(path=str(path),identity=identity(path),sha256=sha(path)))
        # Confirm inputs stayed stable throughout this audit as well.
        for path,expected in prepared['source_identities'].items():require(identity(path)==expected,'Source changed during audit: '+path)
        python_sources=source_manifest(workers)
        result.update(status='pass',finished_ns=time.time_ns(),scope='Measured local reader topology only; shared immutable storage, no network or writer overlap',
            configurations=6,measured_requests=768,distinct_queries=64,requests_per_case=128,
            ids_scores_equal_across_all_cases=True,recall_recomputed_from_exact_truth=True,
            raw_artifacts=artifacts,table=table,workers=workers,banks=banks,source_checks=source_checks,
            metadata_sha256=prepared['metadata_sha256'],library_sha256=prepared['library_sha256'],code_sha256=code_sha,
            excluded=dict(name='cpu1-r1-c1',evidence=excluded),python_sources=python_sources,
            limitations=['Prepared banks have independent native handles/state, but share base vectors, residual, anchors and metadata inode/page cache.',
                'QPS is closed-loop throughput including client post-processing; served_ms covers query.search only.',
                'Opening, targeted eviction and one calibration warmup per context are excluded from served latency and included in cgroup observation.',
                'Python sources are captured at audit time; workers did not record an import-source manifest at their start.',
                'No extrapolation to distributed replicas, multiple NVMe, concurrent live ingestion, or a billion vectors.'])
        lines=['# Measured local 113M reader topology','',
               'All six cases passed the raw-result audit. Each case contains 128 requests over the same 64 validation queries, under a total 4 GB cgroup, with no swap or OOM. Immutable data and metadata cache are shared between the local reader banks.','',
               '| CPUs | Reader banks | Clients | QPS | Median ms | p95 ms | Dense recall@10 | Peak RSS MB | Peak cgroup MB |',
               '| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |']
        for r in table:
            lines.append(f"| {r['cpus']} | {r['replicas']} | {r['clients']} | {r['qps']:.3f} | {r['median_ms']:.3f} | {r['p95_ms']:.3f} | {100*r['recall']:.5f}% | {r['rss_peak_bytes']/1e6:.3f} | {r['cgroup_peak_bytes']/1e6:.3f} |")
        lines+=['','MB and GB are decimal. Opening, cache eviction and warmup are excluded from served latency, included in total cgroup memory. QPS includes client processing between requests. The original unqualified first case is preserved and excluded. No performance projection is made.','']
        with (HERE/'audit-table.md').open('x') as f:f.write('\n'.join(lines));f.flush();os.fsync(f.fileno())
        atomic(HERE/'audit.json',result)
        print(json.dumps(dict(status='pass',configurations=6,measured_requests=768,audit_sha256=sha(HERE/'audit.json'),table=table)))
    except BaseException as exc:
        result.update(status='failed',finished_ns=time.time_ns(),error=repr(exc))
        atomic(HERE/('audit-failed-'+str(time.time_ns())+'.json'),result)
        raise

if __name__=='__main__':main()
