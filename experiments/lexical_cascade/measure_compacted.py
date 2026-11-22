#!/usr/bin/env python3
"""Compare native BMW on byte-identical control vs term-ordered payload copy."""
import argparse
import fcntl
import json
from pathlib import Path
import shutil
import sys

HERE=Path(__file__).resolve().parent
ROOT=HERE.parents[1]
sys.path.insert(0,str(ROOT/'experiments/residual_cascade'))
from measure_category_speed import idle_snapshot,monitored_run
from bench_native import (aggregate,digest,exclusive,identity,load_panel,save,
                          MEMORY_LIMIT,CACHE_BYTES)


def summarize(directory,entries,oracle,provenance):
    by_key={r['query']['key']:r for r in oracle['queries']}
    failures=[];rows=[];baseline={};groups={};comparisons=0
    for entry in entries:
        name=entry['name'];report=json.loads((directory/(name+'.json')).read_text())
        data=[json.loads(line) for line in (directory/(name+'.jsonl')).read_text().splitlines()]
        cfg=report['configuration'];layout=entry['layout']
        if (report['database']!=provenance[layout] or not report['source_unchanged']
                or not report.get('initial_eviction_before_open') or report['affinity']!=[17]
                or cfg['backend']!='block-max-wand-native' or cfg['regime']!=entry['regime']
                or cfg['expected_documents']!=1000000 or cfg['expected_generation']!=3911
                or len(data)!=64):
            failures.append(name+': provenance/configuration mismatch')
        for stage in ('before_open','after_initial_eviction','after_open','after_query','after_close'):
            state=report[stage];events=dict(x.split() for x in state['memory.events'].splitlines())
            if (int(state['memory.max'])!=MEMORY_LIMIT or int(state['memory.peak'])>MEMORY_LIMIT
                    or state['memory.swap.max']!='0' or int(events['oom']) or int(events['oom_kill'])):
                failures.append(name+': memory/OOM failure')
        expected=load_panel(Path(cfg['panel']),'validation',64)
        import random
        random.Random(cfg['order_seed']).shuffle(expected)
        for ordinal,row in enumerate(data):
            if ordinal>=len(expected) or row['query']!=expected[ordinal] or row['ordinal']!=ordinal:
                failures.append(name+': query/order changed')
            if row['top_k']!=100 or row['backend']!='block-max-wand-native':
                failures.append(name+': window/backend changed')
            row=dict(row,layout=layout,run=name)
            rows.append(row);groups.setdefault((entry['regime'],layout),[]).append(row)
            if row['status']=='error':failures.append(name+': '+row['error'])
            if row['status']!='ok':continue
            key=row['query']['key'];truth=by_key.get(key)
            if truth is None or (row['ids'],row['scores'])!=(truth['ids'],truth['scores']):
                failures.append(name+': FTS5 oracle mismatch for '+key)
            else:comparisons+=1
            deterministic={k:v for k,v in row['stats'].items() if k!='text_ms'}
            if deterministic.get('backend')!='block-max-wand-native' or deterministic.get('generation')!=3911:
                failures.append(name+': wrong actual backend/generation')
            old=baseline.setdefault(key,deterministic)
            if deterministic!=old:
                failures.append(name+': pruning/scoring counters changed for '+key)
    tables=[]
    for (regime,layout),group in sorted(groups.items()):
        reports=[json.loads((directory/(name+'.json')).read_text()) for name in {r['run'] for r in group}]
        tables.append(dict(regime=regime,layout=layout,top_k=100,distinct_queries=len({r['query']['key'] for r in group}),
            **aggregate(group),query_rss_max=max(r['resources']['rss_bytes'] for r in group),
            rss_peak=max(r['after_close']['maxrss_bytes'] for r in reports),
            cgroup_peak=max(int(r['after_close']['memory.peak']) for r in reports)))
    timeouts=sum(r['status']=='timeout' for r in rows)
    return dict(verified=not failures and not timeouts and comparisons==512,
        searches=len(rows),comparisons=comparisons,timeouts=timeouts,failures=failures,results=tables,
        notes=['Two fresh copies: unchanged source bytes vs sealed payloads reordered by term/last_id.',
               'Both use the same native kernel, 32MiB aggregate SQLite cache, four readers and one CPU17.',
               'Every worker evicts its private database before opening; cold regime additionally evicts before each query.',
               'Exact FTS5 IDs/scores and native pruning/scoring counters are checked for every completed query.',
               'No VACUUM was applied. File-layout locality is the intended treatment; filesystem extent effects remain measurable via control.',
               'Timeouts remain censored, never successful equivalence checks.'])


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ('layouts','panel','oracle','library','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    parser.add_argument('--timeout',type=float,default=20)
    args=parser.parse_args()
    for name in ('layouts','panel','oracle','library','output'):
        setattr(args,name,getattr(args,name).resolve())
    if args.timeout<=0:raise ValueError('Invalid timeout')
    initial=idle_snapshot()
    manifest=json.loads((args.layouts/'report.json').read_text())
    oracle=json.loads(args.oracle.read_text())
    if (not manifest['verified'] or manifest['source_identity']!=oracle['database']
            or oracle['query_count']!=64 or oracle['missing_queries']):
        raise RuntimeError('Layout proof and exact lexical oracle do not agree')
    databases={kind:args.layouts/(kind+'.db') for kind in ('control','compact')}
    for name,path in databases.items():
        if digest(path)!=manifest[name+'_sha256']:
            raise RuntimeError(name+': database does not match compaction proof')
    panel=json.loads(args.panel.read_text())
    clean=[{k:q[k] for k in ('id','text','split','where','kind') if k in q} for q in panel['queries']]
    if sum(q.get('split')=='validation' for q in clean)!=64:
        raise RuntimeError('Requires the fixed64-query validation panel')
    args.output.mkdir(parents=True,exist_ok=False)
    with (args.output/'controller.lock').open('x+b') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        library=args.output/'native.so';shutil.copy2(args.library,library)
        panel_path=args.output/'panel.json';exclusive(panel_path,dict(queries=clean,source_sha256=digest(args.panel)))
        oracle_path=args.output/'oracle.json';shutil.copy2(args.oracle,oracle_path)
        dependencies=[ROOT/name for name in ('src/text_bmw_native.c','scripts/fissiondb/_text_bmw_native.py',
            'scripts/fissiondb/_text_bmw.py','scripts/fissiondb/text.py','scripts/fissiondb/_ordered_meta.py',
            'scripts/fissiondb/metatypes.py','scripts/fissiondb/__init__.py',
            'experiments/lexical_cascade/bench_native.py','experiments/lexical_cascade/measure_compacted.py',
            'experiments/lexical_cascade/compact_payloads.py','experiments/residual_cascade/measure_category_speed.py')]
        dependencies += [args.panel,args.oracle,args.library,panel_path,oracle_path,library,args.layouts/'report.json']
        frozen={str(path):digest(path) for path in dependencies}
        provenance={name:identity(path) for name,path in databases.items()}
        entries=[]
        for regime in ('retained','evicted'):
            for repeat,layout in enumerate(('control','compact','compact','control')):
                entries.append(dict(name=f'{regime}-{repeat}-{layout}',regime=regime,layout=layout))
        exclusive(args.output/'plan.json',dict(schedule=entries,frozen_sha256=frozen,databases=provenance,
            database_paths={k:str(v) for k,v in databases.items()},initial_state=initial,
            cache_bytes=CACHE_BYTES,readers=4,cpu=17,memory_max=MEMORY_LIMIT,swap_max=0,
            timeout_seconds=args.timeout,top_k=100,expected_documents=1000000,expected_generation=3911))
        completed=[];samples=[];snapshots=[]
        try:
            for entry in entries:
                name=entry['name'];snapshots.append(dict(name=name,**idle_snapshot()))
                save(args.output/'progress.json',dict(state='running',name=name,completed=completed))
                command=['systemd-run','--user','--wait','--pipe','--collect','--unit=fission-lexical-layout-'+name,
                    '-p',f'MemoryMax={MEMORY_LIMIT}','-p','MemorySwapMax=0','-p','AllowedCPUs=17',
                    '--working-directory='+str(ROOT),'/usr/bin/python3','-u',str(HERE/'bench_native.py'),'run',
                    '--database',str(databases[entry['layout']]),'--library',str(library),'--panel',str(panel_path),
                    '--output',str(args.output),'--name',name,'--kind','validation','--regime',entry['regime'],
                    '--count','64','--backend','block-max-wand-native','--timeout',str(args.timeout),
                    '--expected-documents','1000000','--expected-generation','3911']
                monitored_run(command,name,samples)
                snapshots.append(dict(name=name+'-after',**idle_snapshot()));completed.append(name)
                save(args.output/'activity.json',samples);save(args.output/'snapshots.json',snapshots)
            checked={path:dict(expected=value,actual=digest(Path(path))) for path,value in frozen.items()}
            exclusive(args.output/'final-hashes.json',checked)
            if any(v['expected']!=v['actual'] for v in checked.values()):
                raise RuntimeError('Frozen sources changed')
            for name,path in databases.items():
                if identity(path)!=provenance[name] or digest(path)!=manifest[name+'_sha256']:
                    raise RuntimeError(name+': database changed')
            result=summarize(args.output,entries,oracle,provenance)
            exclusive(args.output/'summary.json',result)
            if result['failures']:raise RuntimeError(result['failures'])
            save(args.output/'progress.json',dict(state='complete_verified' if result['verified'] else 'complete_with_censoring',
                searches=result['searches'],comparisons=result['comparisons'],timeouts=result['timeouts']))
            print(json.dumps(result,indent=2),flush=True)
        except BaseException as error:
            save(args.output/'progress.json',dict(state='failed',error=str(error),completed=completed));raise
        finally:
            save(args.output/'activity.json',samples);save(args.output/'snapshots.json',snapshots)


if __name__=='__main__':main()
