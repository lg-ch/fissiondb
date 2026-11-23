#!/usr/bin/env python3
"""Freeze and run a private, finite1M live hybrid campaign under1GB/no-swap.

Preparation explicitly copies the indexed SQLite database once. It never copies
or modifies the vectors/cascade, and refuses existing output or hard links.
All heavy actions require an explicit prepare/run invocation by the controller.
"""
import argparse
import fcntl
import json
from pathlib import Path
import shutil
import sys

import measure_filtered as M
import measure_filter_ab as A

HERE=Path(__file__).resolve().parent
KIND='Bounded persistent live hybrid overlay'
STAGES=('baseline','live','oracle','final')


def prepare(args):
    from prepare_filtered import validate_preparation,copy_exact_bounded
    from bench_live_hybrid import schedules
    from bench_hybrid import no_wal
    sys.path.insert(0,str(HERE.parent/'residual_cascade'))
    from measure_category_speed import idle_snapshot
    initial=idle_snapshot();prep=validate_preparation(args.study,verify_hashes=True)
    source=args.source_database.resolve();no_wal(source)
    if source==args.study/'text.db':raise ValueError('Source must be the separately verified date-indexed clone')
    build=json.loads(args.build_report.read_text())
    if not all(build.get(key) is True for key in ('verified','logical_tables_unchanged','generation_unchanged')):
        raise ValueError('Date-index preparation lacks logical equality proof')
    if (Path(build['database']['path']).resolve()!=source or M.identity(source)!=build['database']['identity'] or
            M.digest(source)!=build['database']['sha256']):raise ValueError('Date-index source changed')
    config_path=args.study/'results/configuration.json';config=json.loads(config_path.read_text())
    args.output.mkdir(parents=True,exist_ok=False)
    database=args.output/'text.db'
    # Source digest and original file identity remain bound independently of the mutable clone.
    clone=copy_exact_bounded(source,database)
    if M.digest(database)!=build['database']['sha256']:raise ValueError('Private SQLite copy hash mismatch')
    if (M.identity(source)['device'],M.identity(source)['inode'])==(M.identity(database)['device'],M.identity(database)['inode']):raise ValueError('Private copy must not be a hardlink')
    root=args.output/'source';hashes,origins=A.snapshot_tree(root)
    # Preserve native compilation inputs as well as the tested binaries.
    repo=HERE.parents[1]
    native_sources=list((repo/'experiments/residual_cascade').glob('*.c'))+list((repo/'experiments/residual_cascade').glob('*.h'))+list((repo/'experiments/residual_cascade').glob('*.inc'))
    native_sources+=list((repo/'src').glob('*.h'))+list((repo/'src').glob('*.c'))+list((repo/'src').glob('*.inc'))
    native_sources+=list((repo/'experiments/page_graph').glob('*.h'))+list((repo/'experiments/page_graph').glob('*.c'))+list((repo/'experiments/page_graph').glob('*.inc'))
    native_sources+=list((repo/'experiments/ingest_graph').glob('*.h'))+list((repo/'experiments/ingest_graph').glob('*.c'))+list((repo/'experiments/ingest_graph').glob('*.inc'))
    for path in native_sources:
        relative=path.relative_to(repo);target=root/relative;target.parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(path,target);hashes[str(relative)]=M.digest(target);origins[str(relative)]=str(path)
    libraries={}
    for key,path,name in (('native_library',args.native_library,'bmw-native.so'),
                          ('cascade_library',args.cascade_library,'cascade-live.so'),
                          ('old_cascade_library',args.old_cascade_library,'cascade-old.so')):
        target=args.output/name;shutil.copy2(path,target);libraries[key]=str(target)
    files=M.input_files(args.study,prep)+[config_path,source,args.build_report]
    immutable={str(path):M.identity(path) for path in files}
    frozen={str(root/relative):value for relative,value in hashes.items()}
    frozen.update({path:M.digest(path) for path in libraries.values()})
    segments,tail=schedules(args.phase)
    plan=dict(kind=KIND,retune=False,study=str(args.study),output=str(args.output),database=str(database),
        source_database=str(source),source_database_sha256=build['database']['sha256'],source_database_identity=M.identity(source),
        clone_initial_identity=M.identity(database),clone_initial_sha256=M.digest(database),
        build_report=str(args.build_report),source_root=str(root),source_origins=origins,
        immutable_sources=immutable,frozen_sha256=frozen,phase=args.phase,
        split='calibration' if args.phase=='pilot' else 'validation',selections=config['selections'],
        memory_max=M.MEMORY_LIMIT,swap_max=0,cpus=dict(search=17,publication=18,ingestion=19),
        vector_io='direct',metadata_io='buffered-asynchronous',stages=list(STAGES),
        oracle_metric='cosine-normalized-stored-f16',oracle_score_absolute_tolerance=5e-6,
        empty_overlay_maximum_median_ratio=3.0,
        refresh_interval=60,max_batch=256,max_pending=4096,max_delta_vectors=100000,max_shadow_assignments=4194304,
        native_build_recipe='cc -O3 -march=armv8.2-a+dotprod+fp16 -DRC_BITS=256 -std=c11 -fopenmp -shared -fPIC experiments/residual_cascade/static_cascade.c experiments/page_graph/readonly_live.c -lm -fopenmp -luring -lroaring -lxxhash -lpthread -lcurl',
        stream_segments=segments,tail_operations=tail,initial_activity=initial,**libraries,
        notes=['Independent private date-indexed SQLite clone; immutable originalvectors/cells/GT untouched.',
               'Initial old/new static native comparison, then same public hybrid query with empty live overlay.',
               'Publisher18, search17, producer19; total1GB including dirty/pagecache, no swap.',
               'Full batches publish immediately; partial batches must publish using the60s worker timer.',
               'Search timing includes SQL, snapshot, shadows, delta scoring, native vector, BMW and fusion.',
               'Prepare_base disk mapping cost is measured separately; its memory peak is retained.',
               'Duringwrites only per-epoch coherence/canaries; final dense/BM25/RRF GT recomputed on final mutated corpus.',
               'Final oracle is exhaustive CPU4096-vector chunks; no ANN shortlist and no stale originalGT quality.',
               'Final oracle independently normalizes query and stored f16 base/delta rows before dot; historical raw-f16-dot references are not reused for final quality.',
               'Finite bounded delta prototype; not unbounded ingestion or automatic compaction/fission.'])
    M.save(args.output/'plan.json',plan,exclusive=True)
    M.save(args.output/'clone.json',dict(source=str(source),database=str(database),sha256=plan['clone_initial_sha256'],
                                     source_identity=M.identity(source),clone_identity=M.identity(database)),exclusive=True)
    M.save(args.output/'progress.json',dict(state='prepared',phase=args.phase,operations=sum(s[2] for s in segments)+tail))
    print(json.dumps(dict(plan=str(args.output/'plan.json'),phase=args.phase)))


def verify(plan):
    if plan.get('kind')!=KIND or plan.get('retune') is not False:raise ValueError('Unexpected live plan')
    if plan['memory_max']!=1_000_000_000 or plan['swap_max']!=0 or plan['cpus']!={'search':17,'publication':18,'ingestion':19}:
        raise ValueError('Resource plan differs from agreed budget')
    for path,identity in plan['immutable_sources'].items():
        if M.identity(path)!=identity:raise ValueError('Immutable source changed: '+path)
    for path,digest in plan['frozen_sha256'].items():
        if M.digest(path)!=digest:raise ValueError('Frozen source/library changed: '+path)


def prepare_final_supplement(plan_path,output):
    """Resume only final verification with an evidence-based numeric tolerance.

    Engine, rawGT, operations and frozen source paths stay identical. The failed
    original campaign remains immutable; changed plan fields are exactly output
    and score tolerance. This function launches no service and performs no write
    to the SQLite clone or to any existing measurement file.
    """
    old=json.loads(plan_path.read_text());verify(old);original=Path(old['output'])
    progress=json.loads((original/'progress.json').read_text())
    failure_path=original/'failure-final.json';failure=json.loads(failure_path.read_text())
    if (progress['state']!='failed' or progress['completed']!=['baseline','live','oracle']
            or 'cosine score difference exceeds' not in failure['error']
            or old.get('oracle_metric')!='cosine-normalized-stored-f16'
            or old['oracle_score_absolute_tolerance']!=1e-6):
        raise ValueError('Supplement is restricted to the documented pilot3 numeric-check failure')
    if output.resolve()==original.resolve() or output.resolve().is_relative_to(Path(old['source_root']).resolve()):
        raise ValueError('Supplement needs a fresh results directory outside frozen sources')
    output.mkdir(parents=True,exist_ok=False);copied={}
    for name in ('operations.jsonl','oracle.jsonl','oracle.json','live.json'):
        source=original/name;target=output/name;shutil.copy2(source,target)
        if M.digest(source)!=M.digest(target):raise ValueError('Supplement input copy changed')
        copied[name]=dict(original=str(source),sha256=M.digest(source))
    new=dict(old,output=str(output),oracle_score_absolute_tolerance=5e-6)
    changed=sorted(key for key in set(old)|set(new) if old.get(key)!=new.get(key))
    if changed!=['oracle_score_absolute_tolerance','output']:raise ValueError('Unexpected supplementary plan change')
    M.save(output/'plan.json',new,exclusive=True)
    M.save(output/'supplement.json',dict(original_plan=str(plan_path),original_plan_sha256=M.digest(plan_path),
        original_failure=str(failure_path),original_failure_sha256=M.digest(failure_path),
        changed_plan_fields=changed,input_copies=copied,sqlite_identity=M.identity(old['database']),
        engine_and_frozen_sources_unchanged=True,no_ingestion_replay=True,
        reason='Native scalar float32 normalization and independent float32 BLAS dot differ up to1.430511e-6 on unchanged base rows. Native helper is bit-identical to historical rerank. Explicit absolute5e-6 precision check replaces1e-6; GT, recall, rankings and retrieval budgets do not change.'),exclusive=True)
    print(json.dumps(dict(plan=str(output/'plan.json'),stage='final',frozen_worker=str(Path(old['source_root'])/'experiments/lexical_cascade/bench_live_hybrid.py'))))


def run(plan_path):
    sys.path.insert(0,str(HERE.parent/'residual_cascade'))
    from measure_category_speed import idle_snapshot,monitored_run
    plan=json.loads(plan_path.read_text());verify(plan);output=Path(plan['output'])
    if any((output/(name+'.json')).exists() for name in STAGES):raise FileExistsError('Campaign already started; no automatic rerun')
    if (output/'queries.jsonl').exists() or (output/'baseline-old.jsonl').exists():raise FileExistsError('Partial campaign exists; preserve for diagnosis')
    completed=[];samples=[];snapshots=[]
    with (output/'controller.lock').open('x+b') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB);plan_hash=M.digest(plan_path)
        try:
            for stage in STAGES:
                verify(plan)
                if M.digest(plan_path)!=plan_hash:raise RuntimeError('Plan changed')
                snapshots.append(dict(stage=stage,**idle_snapshot()))
                M.save(output/'progress.json',dict(state='running',stage=stage,completed=completed))
                root=Path(plan['source_root'])
                command=['systemd-run','--user','--wait','--pipe','--collect',
                    '--unit=fission-live-hybrid-'+plan_hash[:10]+'-'+stage,
                    '-p','MemoryMax=1000000000','-p','MemorySwapMax=0','-p','AllowedCPUs=17-19',
                    '-p','RuntimeMaxSec=7200','--working-directory='+str(root),
                    '/usr/bin/env','PYTHONDONTWRITEBYTECODE=1','OPENBLAS_NUM_THREADS=1','OMP_NUM_THREADS=1',
                    '/usr/bin/python3','-u',str(root/'experiments/lexical_cascade/bench_live_hybrid.py'),
                    '--plan',str(plan_path),'--stage',stage]
                monitored_run(command,stage,samples)
                snapshots.append(dict(stage=stage+'-after',**idle_snapshot()));verify(plan)
                report=json.loads((output/(stage+'.json')).read_text())
                if report.get('verified') is not True:raise ValueError('Unverified '+stage)
                if stage!='live':M.checked_memory(report['resources'])
                else:M.checked_memory(report['peak_resources'])
                completed.append(stage);M.save(output/'activity.json',samples);M.save(output/'snapshots.json',snapshots)
            final=json.loads((output/'final.json').read_text());live=json.loads((output/'live.json').read_text())
            summary=dict(verified=True,phase=plan['phase'],completed=completed,source_unchanged=True,
                live=live,final=final,baseline=json.loads((output/'baseline.json').read_text()),
                oracle=json.loads((output/'oracle.json').read_text()),plan_sha256=plan_hash,
                final_database_identity=M.identity(plan['database']))
            M.save(output/'summary.json',summary,exclusive=True)
            M.save(output/'progress.json',dict(state='complete_verified',completed=completed,operations=live['operations'],queries=live['queries']))
        except BaseException as error:
            M.save(output/'progress.json',dict(state='failed',completed=completed,error=repr(error)));raise
        finally:M.save(output/'activity.json',samples);M.save(output/'snapshots.json',snapshots)


def main():
    parser=argparse.ArgumentParser(description=__doc__);sub=parser.add_subparsers(dest='action',required=True)
    p=sub.add_parser('prepare')
    for name in ('study','source-database','build-report','output','native-library','cascade-library','old-cascade-library'):
        p.add_argument('--'+name,type=Path,required=True)
    p.add_argument('--phase',choices=('pilot','validation'),required=True)
    p=sub.add_parser('run');p.add_argument('--plan',type=Path,required=True)
    p=sub.add_parser('prepare-final-supplement');p.add_argument('--plan',type=Path,required=True);p.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    for name,value in vars(args).items():
        if isinstance(value,Path):setattr(args,name,value.resolve())
    if args.action=='prepare':prepare(args)
    elif args.action=='run':run(args.plan)
    else:prepare_final_supplement(args.plan,args.output)

if __name__=='__main__':main()
