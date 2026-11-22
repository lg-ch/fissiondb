#!/usr/bin/env python3
"""Compare ordered-column SCAN and covering range search on one indexed clone.

The parent prepares the private clone and builds its index separately. This
controller never copies/modifies a database and never builds an index. Shared
file placement, sources, native libraries, budgets, predicates and truth are
fixed for both modes; only the baseline's ordered enumeration is INDEXED BY sqlite_autoindex_ordered_values_1.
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
ROOT=HERE.parents[1]
CASES=('unfiltered','cat1','date1','date01','cat_and_date')
KIND='Ordered-range index access-path A/B'


def checked_build(study,database,report_path):
    report=json.loads(report_path.read_text())
    if not all(report.get(key) is True for key in ('verified','logical_tables_unchanged','generation_unchanged')):
        raise ValueError('Build report must prove logical tables and generation unchanged')
    source,clone=report['source_database'],report['database']
    preparation=json.loads((study/'report.json').read_text())
    if Path(source['path']).resolve()!=(study/'text.db').resolve() or Path(clone['path']).resolve()!=database.resolve():
        raise ValueError('Build report names a different original or clone')
    if database.resolve()==(study/'text.db').resolve():
        raise ValueError('Measurement must use an independent private clone')
    if M.identity(source['path'])!=source['identity'] or M.identity(database)!=clone['identity']:
        raise ValueError('Original or indexed clone changed after build')
    if (source['identity']['device'],source['identity']['inode'])==(clone['identity']['device'],clone['identity']['inode']):
        raise ValueError('Private clone must not be a hard link to the original')
    if (source['sha256']!=preparation['database']['sha256'] or M.digest(database)!=clone['sha256']):
        raise ValueError('Indexed clone/build hash differs')
    return report


def prepare(args):
    from prepare_filtered import validate_preparation
    sys.path.insert(0,str(HERE.parent/'residual_cascade'))
    from measure_category_speed import idle_snapshot
    initial=idle_snapshot()
    prep=validate_preparation(args.study,verify_hashes=True)
    build=checked_build(args.study,args.database,args.build_report)
    config_path=args.study/'results/configuration.json'
    config=json.loads(config_path.read_text())
    old_native=args.study/'results/bmw-native.so';old_cascade=args.study/'results/cascade256.so'
    M.checked_libraries(prep,old_native,old_cascade)
    cases=tuple(args.cases or CASES)
    if any(case not in CASES for case in cases):raise ValueError('Unknown ordered-index experiment case')
    planned=A.schedule(config['selections'],args.phase,cases)
    for item in planned:item['name']='date-'+item['name']
    args.output.mkdir(parents=True,exist_ok=False)
    with (args.output/'prepare.lock').open('x+b') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        root=args.output/'source'
        hashes,origins=A.snapshot_tree(root)
        native=root/'bmw-native.so';cascade=args.output/'cascade256.so'
        shutil.copy2(args.native_library,native);shutil.copy2(old_cascade,cascade)
        shared=dict(root=str(root),native_library=str(native),native_sha256=M.digest(native),
                    source_sha256=hashes,source_origins=origins)
        files=M.input_files(args.study,prep)+[config_path,args.database,args.build_report]
        source={str(path):M.identity(path) for path in files}
        frozen={str(path):M.digest(path) for path in files if path.suffix in ('.json','.npz')}
        panel=json.loads((args.study/'panel.json').read_text())
        split='calibration' if args.phase=='pilot' else 'validation'
        plan=dict(kind=KIND,retune=False,phase=args.phase,split=split,study=str(args.study),output=str(args.output),
            original_configuration=str(config_path),original_configuration_sha256=M.digest(config_path),
            query_ids=M.query_ids(panel,split),cases=list(cases),schedule=planned,
            variants={'baseline':shared,'candidate':shared},historical_native_library=str(old_native),
            source=source,frozen_sha256=frozen,cascade_library=str(cascade),cascade_sha256=M.digest(cascade),
            database=str(args.database),database_identity=M.identity(args.database),database_sha256=build['database']['sha256'],
            build_report=str(args.build_report),build_report_sha256=M.digest(args.build_report),
            memory_max=M.MEMORY_LIMIT,swap_max=0,cpu=M.CPU,lexical_timeout_seconds=30,initial_state=initial,
            vector_io='direct',metadata_io='buffered-asynchronous',index_name='ordered_values_by_range',
            notes=['Both variants use the SAME indexed clone, sources and native binaries.',
                   'Baseline changes only native ordered-values enumeration with INDEXED BY sqlite_autoindex_ordered_values_1.',
                   'NOT INDEXED was rejected before measurement because SQLite3.45.1 still used the secondary range index on WITHOUT ROWID.',
                   'Candidate is the unmodified public API; covering range-index plan required.',
                   'Original study/GT remain unchanged; clone is explicitly bound as database override.',
                   'Index build/copy costs are outside query timing and recorded separately in build_report.',
                   'No recalibration or layout attribution: fixed old budgets and same file pages.',
                   'Same historical16/64 panel, not a fresh independent holdout.'])
        M.save(args.output/'plan.json',plan,exclusive=True)
        M.save(args.output/'progress.json',dict(state='prepared',runs=len(planned),queries=len(plan['query_ids'])))
        print(json.dumps(dict(plan=str(args.output/'plan.json'),runs=len(planned),queries_per_run=len(plan['query_ids']))))


def checked_report(report,item,plan):
    if Path(report['database_override']).resolve()!=Path(plan['database']).resolve():
        raise ValueError('Worker used a different SQLite clone')
    if (report['build_report_sha256']!=plan['build_report_sha256']
            or report['source'].get(plan['database'])!=plan['database_identity']):
        raise ValueError('Worker clone/build provenance differs')
    plans=report['ordered_query_plans']
    ordered=[entry for entry in plans if 'ordered_values' in entry['sql']]
    expect_ordered=item['case'] in ('date1','date01','cat_and_date')
    if bool(ordered)!=expect_ordered:raise ValueError('Missing or unexpected ordered query plan')
    for entry in ordered:
        details=[row[3] for row in entry['plan']]
        if item['variant']=='baseline':
            if ('INDEXED BY sqlite_autoindex_ordered_values_1' not in entry['sql'] or not any('SCAN ov' in detail for detail in details)
                    or any('ordered_values_by_range' in detail for detail in details)):
                raise ValueError('Baseline did not scan the same indexed file')
        elif ('INDEXED BY sqlite_autoindex_ordered_values_1' in entry['sql'] or
              not any('SEARCH ov USING COVERING INDEX ordered_values_by_range' in detail for detail in details)):
            raise ValueError('Candidate did not use the covering index')


def summarize(plan_path):
    plan=json.loads(plan_path.read_text());output=Path(plan['output'])
    result=A.summarize(plan_path)
    for item in plan['schedule']:
        path=output/(item['name']+'.json')
        if not path.exists():continue
        try:checked_report(json.loads(path.read_text()),item,plan)
        except (ValueError,KeyError) as error:result['failures'].append(item['name']+': '+str(error))
    result['verified']=not result['failures'] and result['passes']==len(plan['schedule'])
    result['build_report']=plan['build_report'];result['build_report_sha256']=plan['build_report_sha256']
    result['same_indexed_database_for_both_variants']=plan['database']
    result['notes']+=['Baseline INDEXED BY sqlite_autoindex_ordered_values_1 versus public covering-index path on the SAME database file.',
                      'No original corpus, cell, residue, GT, predicate or budget changed.']
    M.save(output/'summary.json',result)
    return result


def run(plan_path):
    sys.path.insert(0,str(HERE.parent/'residual_cascade'))
    from measure_category_speed import idle_snapshot,monitored_run
    plan=json.loads(plan_path.read_text());output=Path(plan['output'])
    if plan.get('kind')!=KIND or plan.get('retune') is not False:raise ValueError('Wrong date-index plan')
    A.verify(plan)
    if any((output/(item['name']+suffix)).exists() for item in plan['schedule'] for suffix in ('.json','.jsonl')):
        raise FileExistsError('Output already has measurements; no silent rerun')
    completed=[];samples=[];snapshots=[]
    with (output/'controller.lock').open('a+b') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB);plan_hash=M.digest(plan_path)
        try:
            for item in plan['schedule']:
                if M.digest(plan_path)!=plan_hash:raise RuntimeError('Frozen plan changed')
                A.verify(plan);snapshots.append(dict(name=item['name'],**idle_snapshot()))
                M.save(output/'progress.json',dict(state='running',completed=completed,**item))
                root=Path(plan['variants'][item['variant']]['root'])
                command=['systemd-run','--user','--wait','--pipe','--collect',
                    '--unit=fission-date-index-'+plan_hash[:10]+'-'+item['name'],
                    '-p',f'MemoryMax={M.MEMORY_LIMIT}','-p','MemorySwapMax=0','-p',f'AllowedCPUs={M.CPU}',
                    '-p','RuntimeMaxSec=3600','--working-directory='+str(root),
                    '/usr/bin/env','PYTHONDONTWRITEBYTECODE=1','OPENBLAS_NUM_THREADS=1','OMP_NUM_THREADS=1',
                    '/usr/bin/python3','-u',str(root/'experiments/lexical_cascade/bench_date_index.py'),
                    '--plan',str(plan_path),'--name',item['name']]
                monitored_run(command,item['name'],samples)
                snapshots.append(dict(name=item['name']+'-after',**idle_snapshot()))
                if M.digest(plan_path)!=plan_hash:raise RuntimeError('Frozen plan changed')
                A.verify(plan)
                report=json.loads((output/(item['name']+'.json')).read_text());checked_report(report,item,plan)
                completed.append(item['name'])
                M.save(output/'activity.json',samples);M.save(output/'snapshots.json',snapshots)
            result=summarize(plan_path)
            if not result['verified']:raise RuntimeError(result['failures'])
            M.save(output/'progress.json',dict(state='complete_verified',completed=completed,
                searches=result['searches'],exact_repeated_comparisons=result['exact_repeated_comparisons']))
        except BaseException as error:
            M.save(output/'progress.json',dict(state='failed',completed=completed,error=repr(error)));raise
        finally:
            M.save(output/'activity.json',samples);M.save(output/'snapshots.json',snapshots)


def main():
    parser=argparse.ArgumentParser(description=__doc__);sub=parser.add_subparsers(dest='action',required=True)
    prep=sub.add_parser('prepare')
    for name in ('study','database','build-report','output','native-library'):
        prep.add_argument('--'+name,type=Path,required=True)
    prep.add_argument('--phase',choices=('pilot','validation'),required=True)
    prep.add_argument('--cases',nargs='+',choices=CASES)
    for name in ('run','summarize'):
        child=sub.add_parser(name);child.add_argument('--plan',type=Path,required=True)
    args=parser.parse_args()
    for key,value in vars(args).items():
        if isinstance(value,Path):setattr(args,key,value.resolve())
    if args.action=='prepare':prepare(args)
    elif args.action=='run':run(args.plan)
    else:
        result=summarize(args.plan)
        print(json.dumps(dict(verified=result['verified'],searches=result['searches'],failures=result['failures'])))


if __name__=='__main__':main()
