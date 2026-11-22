#!/usr/bin/env python3
"""Freeze and measure the 1M lexical comparison; never starts implicitly."""
import argparse
import fcntl
import json
from pathlib import Path
import shutil
import sys

HERE=Path(__file__).resolve().parent
ROOT=HERE.parents[1]
sys.path.insert(0,str(ROOT/'experiments/residual_cascade'))
from measure_category_speed import idle_snapshot, monitored_run
from bench_native import digest, exclusive, identity, save, summarize, MEMORY_LIMIT


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database',type=Path,required=True)
    parser.add_argument('--panel',type=Path,required=True)
    parser.add_argument('--library',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True,help='New exclusive output directory')
    parser.add_argument('--pilot-panel',type=Path,default=Path('/home/chatelet/fission-text-real-msmarco-20261025/manifest.json'))
    parser.add_argument('--validation-count',type=int,default=64)
    parser.add_argument('--evicted-count',type=int,default=64)
    parser.add_argument('--timeout',type=float,default=20)
    parser.add_argument('--expected-documents',type=int,default=1000000)
    parser.add_argument('--expected-generation',type=int,default=3911)
    parser.add_argument('--skip-pilot',action='store_true',help='Explicitly omit historical diagnostic only')
    args=parser.parse_args()
    for name in ('database','panel','library','output','pilot_panel'):
        setattr(args,name,getattr(args,name).resolve())
    if args.validation_count<1 or args.evicted_count<1 or args.timeout<=0:parser.error('Invalid count/deadline')
    initial=idle_snapshot()
    raw=json.loads(args.panel.read_text());queries=raw['queries']
    if any(not isinstance(q.get('text'),str) or not q.get('id') for q in queries):raise ValueError('Invalid panel')
    clean=[{k:q[k] for k in ('id','text','split','where','kind') if k in q} for q in queries]
    available=sum(q.get('split')=='validation' for q in clean)
    if max(args.validation_count,args.evicted_count)>available:raise ValueError('Insufficient validation queries')
    original_pilot=json.loads(args.pilot_panel.read_text())
    pilot={'panel':original_pilot['panel'],'source_sha256':digest(args.pilot_panel)}
    args.output.mkdir(parents=True,exist_ok=False)
    with (args.output/'controller.lock').open('x+b') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        library=args.output/'native.so';shutil.copy2(args.library,library)
        panel=args.output/'validation-panel.json';exclusive(panel,dict(queries=clean,source_sha256=digest(args.panel)))
        pilot_path=args.output/'pilot-panel.json';exclusive(pilot_path,pilot)
        dependencies=[ROOT/name for name in (
            'src/text_bmw_native.c','scripts/fissiondb/_text_bmw_native.py',
            'scripts/fissiondb/_text_bmw.py','scripts/fissiondb/text.py',
            'scripts/fissiondb/_ordered_meta.py','scripts/fissiondb/metatypes.py',
            'scripts/fissiondb/__init__.py','experiments/lexical_cascade/bench_native.py',
            'experiments/lexical_cascade/measure_native.py',
            'experiments/residual_cascade/measure_category_speed.py')]
        dependencies += [args.panel,args.pilot_panel,panel,pilot_path,library,args.library]
        frozen={str(p):digest(p) for p in dependencies}
        source=identity(args.database);entries=[]
        if not args.skip_pilot:entries.append(dict(name='pilot-three-backends',kind='pilot',regime='retained',count=12,backend='block-max-wand-native',panel=str(pilot_path)))
        for regime,count in (('retained',args.validation_count),('evicted',args.evicted_count)):
            for repeat,backend in enumerate(('fts5','block-max-wand-native','block-max-wand-native','fts5')):
                entries.append(dict(name=f'{regime}-{repeat}-{backend}',kind='validation',regime=regime,
                                    count=count,backend=backend,panel=str(panel)))
        exclusive(args.output/'plan.json',dict(schedule=entries,frozen_sha256=frozen,database=source,
            database_path=str(args.database),initial_state=initial,cache_bytes=32*1024**2,readers=4,
            cpu=17,memory_max=MEMORY_LIMIT,swap_max=0,timeout_seconds=args.timeout,
            expected_documents=args.expected_documents,expected_generation=args.expected_generation,
            notes=['Pilot:12historicalcases, top10/100, three explicitly forced backends in rotating order.',
                   'Validation:independent prepared query panel, top100, FTS5/native/native/FTS5 in each cache regime.',
                   'Every worker evicts the private database before opening SQLite to avoid retaining pages charged to a preceding cgroup.',
                   'Evicted:SQLite shrink_memory on every connection plus DONTNEED on private text.db before timing.',
                   'All timeouts retained as censored observations; no false proof of exactness.']))
        completed=[];samples=[];snapshots=[]
        try:
            for entry in entries:
                name=entry['name'];snapshots.append(dict(name=name,**idle_snapshot()))
                save(args.output/'progress.json',dict(state='running',name=name,completed=completed))
                command=['systemd-run','--user','--wait','--pipe','--collect',
                    '--unit=fission-lexical-'+name,'-p',f'MemoryMax={MEMORY_LIMIT}','-p','MemorySwapMax=0',
                    '-p','AllowedCPUs=17','--working-directory='+str(ROOT),'/usr/bin/python3','-u',
                    str(HERE/'bench_native.py'),'run','--database',str(args.database),
                    '--library',str(library),'--panel',entry['panel'],'--output',str(args.output),
                    '--name',name,'--kind',entry['kind'],'--regime',entry['regime'],
                    '--count',str(entry['count']),'--backend',entry['backend'],
                    '--timeout',str(args.timeout),'--expected-documents',str(args.expected_documents),
                    '--expected-generation',str(args.expected_generation)]
                monitored_run(command,name,samples)
                snapshots.append(dict(name=name+'-after',**idle_snapshot()))
                completed.append(name)
                save(args.output/'activity.json',samples);save(args.output/'snapshots.json',snapshots)
            checked={path:dict(expected=value,actual=digest(Path(path))) for path,value in frozen.items()}
            exclusive(args.output/'final-hashes.json',checked)
            if any(v['expected']!=v['actual'] for v in checked.values()) or identity(args.database)!=source:
                raise RuntimeError('Frozen source changed during measurement')
            result,truth=summarize(args.output,completed)
            exclusive(args.output/'summary.json',result);exclusive(args.output/'lexical-ground-truth.json',truth)
            if result['failures']:raise RuntimeError(result['failures'])
            save(args.output/'progress.json',dict(state='complete_verified' if result['verified'] else 'complete_with_censoring',
                runs=completed,searches=result['searches'],comparisons=result['comparisons'],unverified=result['unverified'],timeouts=result['timeouts']))
            print(json.dumps(result,indent=2),flush=True)
        except BaseException as error:
            save(args.output/'progress.json',dict(state='failed',error=str(error),completed=completed));raise
        finally:
            save(args.output/'activity.json',samples);save(args.output/'snapshots.json',snapshots)


if __name__=='__main__':main()
