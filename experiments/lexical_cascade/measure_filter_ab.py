#!/usr/bin/env python3
"""Freeze and measure exact filtered hybrid retrieval before/after optimization.

Prepare makes only a small source/library snapshot. Run serializes bounded
workers on one CPU; every pass retains all queries, failures and outliers.
"""
import argparse
import fcntl
import json
import os
from pathlib import Path
import shutil
import sys

import measure_filtered as M

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
ALLOWED_CHANGED = {'scripts/fissiondb/text.py', 'scripts/fissiondb/_text_bmw_native.py',
                   'scripts/fissiondb/_ordered_meta.py', 'src/text_bmw_native.c'}


def schedule(selections, phase, cases):
    if not cases or len(set(cases)) != len(cases) or any(case not in M.CASES for case in cases):
        raise ValueError('Expected unique fixed cases')
    result = []
    variants = ('baseline','candidate') if phase == 'pilot' else ('baseline','candidate','candidate','baseline')
    for regime in ('retained','evicted'):
        for ordinal, variant in enumerate(variants):
            ordered = cases if ordinal % 2 == 0 else tuple(reversed(cases))
            for case in ordered:
                selected = selections[case]
                if not selected['validate']:
                    raise ValueError('Cannot measure a case rejected by original calibration')
                result.append(dict(name=f'{phase}-{regime}-{ordinal}-{case}-{variant}',
                    case=case, variant=variant, regime=regime, repeat=ordinal,
                    **{key:selected[key] for key in ('probes','pool','rerank','lexical_window','vector_window','rank_constant','top_k')}))
    return result


def snapshot_tree(destination, historical=None):
    files = list((ROOT/'scripts/fissiondb').glob('*.py'))
    for directory in ('experiments/residual_cascade','experiments/lexical_cascade'):
        files += list((ROOT/directory).glob('*.py'))
    files += [ROOT/'src/text_bmw_native.c']
    origins = {}
    for source in files:
        relative = source.relative_to(ROOT)
        old = historical/relative if historical else None
        selected = old if old and old.is_file() else source
        target = destination/relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(selected, target)
        origins[str(relative)] = str(selected)
    if historical:
        manifest = json.loads((historical/'manifest.json').read_text())['original_sha256']
        for relative, source in origins.items():
            if Path(source).is_relative_to(historical):
                expected = manifest.get(str(ROOT/relative))
                if expected is None or M.digest(destination/relative) != expected:
                    raise ValueError('Historical source does not match archived manifest: '+relative)
    return {relative:M.digest(destination/relative) for relative in origins}, origins


def prepare(args):
    from prepare_filtered import validate_preparation
    sys.path.insert(0, str(HERE.parent/'residual_cascade'))
    from measure_category_speed import idle_snapshot
    initial = idle_snapshot()
    prep = validate_preparation(args.study, verify_hashes=True)
    old_config_path = args.study/'results/configuration.json'
    old_config = json.loads(old_config_path.read_text())
    baseline = args.study/'results/bmw-native.so'
    cascade_source = args.study/'results/cascade256.so'
    M.checked_libraries(prep, baseline, cascade_source)
    if M.digest(args.native_library) == M.digest(baseline):
        raise ValueError('Candidate binary is identical to baseline')
    cases = tuple(args.cases or M.CASES)
    planned = schedule(old_config['selections'], args.phase, cases)
    args.output.mkdir(parents=True, exist_ok=False)
    with (args.output/'prepare.lock').open('x+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        cascade = args.output/'cascade256.so'
        shutil.copy2(cascade_source, cascade)
        variants = {}
        for variant, library in (('baseline',baseline),('candidate',args.native_library)):
            root = args.output/variant
            hashes, origins = snapshot_tree(root,
                args.study/'results/source-snapshot' if variant == 'baseline' else None)
            native = root/'bmw-native.so'
            shutil.copy2(library, native)
            variants[variant] = dict(root=str(root), native_library=str(native), native_sha256=M.digest(native),
                                     source_sha256=hashes, source_origins=origins)
        changed = [name for name, digest in variants['baseline']['source_sha256'].items()
                   if variants['candidate']['source_sha256'].get(name) != digest]
        if not set(changed) <= ALLOWED_CHANGED:
            raise ValueError('Unexpected benchmark/vector/helper change between variants: '+str(changed))
        files = M.input_files(args.study, prep)+[old_config_path]
        source = {str(path):M.identity(path) for path in files}
        frozen = {str(path):M.digest(path) for path in files if path.suffix in ('.json','.npz')}
        panel = json.loads((args.study/'panel.json').read_text())
        split = 'calibration' if args.phase == 'pilot' else 'validation'
        plan = dict(kind='Frozen filtered hybrid lossless A/B', retune=False, phase=args.phase, split=split,
            study=str(args.study), output=str(args.output), original_configuration=str(old_config_path),
            original_configuration_sha256=M.digest(old_config_path), query_ids=M.query_ids(panel, split),
            cases=list(cases), schedule=planned, variants=variants, changed_sources=changed,
            source=source, frozen_sha256=frozen, cascade_library=str(cascade), cascade_sha256=M.digest(cascade),
            memory_max=M.MEMORY_LIMIT, swap_max=0, cpu=M.CPU, lexical_timeout_seconds=30,
            initial_state=initial, vector_io='direct', metadata_io='buffered-asynchronous',
            notes=['No recalibration; exact original budgets and per-query metadata predicates.',
                   'Both branches and RRF IDs/scores must match baseline exactly.',
                   'Algorithmic lexical counters may change; vector non-timing counters must remain identical.',
                   'All eligibility preparation is charged within the public search call.',
                   'Same SQLite file is initially evicted for every separately bounded process.',
                   'Pilot uses16calibration queries, validation64historical queries, never a new independent holdout.',
                   'Source/library copies only; no corpus copy, reindexing or metadata mutation.'])
        M.save(args.output/'plan.json', plan, exclusive=True)
        M.save(args.output/'progress.json', dict(state='prepared', runs=len(planned), queries=len(plan['query_ids'])))
        print(json.dumps(dict(plan=str(args.output/'plan.json'), runs=len(planned), queries_per_run=len(plan['query_ids']))))


def verify(plan):
    for path, expected in plan['source'].items():
        if M.identity(path) != expected:
            raise RuntimeError('Immutable input identity changed: '+path)
    for path, expected in plan['frozen_sha256'].items():
        if M.digest(path) != expected:
            raise RuntimeError('Frozen manifest/reference changed: '+path)
    for variant in plan['variants'].values():
        if M.digest(variant['native_library']) != variant['native_sha256']:
            raise RuntimeError('Frozen native library changed')
        for relative, expected in variant['source_sha256'].items():
            if M.digest(Path(variant['root'])/relative) != expected:
                raise RuntimeError('Frozen variant source changed: '+relative)
    if M.digest(plan['cascade_library']) != plan['cascade_sha256']:
        raise RuntimeError('Frozen vector library changed')


def vector_counters(value):
    """Strip timing only; keep all candidates, metadata counts and logical IO."""
    if isinstance(value, dict):
        return {key:vector_counters(item) for key,item in value.items()
                if not key.endswith(('_ns','_us','_ms','_seconds'))}
    return value


def compare_rows(reference, candidate):
    for key in ('query_id','where','eligible_count','selectivity','probes','split'):
        if candidate[key] != reference[key]:
            raise ValueError('A/B query/configuration differs: '+key)
    if reference['status'] != 'ok' or candidate['status'] != 'ok':
        raise ValueError('Censored/error query cannot establish lossless equivalence')
    for key in ('lexical','dense','rrf'):
        if candidate[key] != reference[key]:
            raise ValueError('A/B IDs or scores differ: '+key)
    for key in ('dense_recall_at_10','dense_recall_at_100','rrf_recall_at_10'):
        if candidate[key] != reference[key]:
            raise ValueError('A/B quality changed: '+key)
    if vector_counters(candidate['stats']['vector']) != vector_counters(reference['stats']['vector']):
        raise ValueError('Vector candidate/IO/metadata work changed')


def summarize(plan_path):
    import bench_filtered as F
    plan = json.loads(Path(plan_path).read_text())
    output = Path(plan['output'])
    grouped, references, failures, reports = {}, {}, [], {}
    compared = 0
    for item in plan['schedule']:
        path = output/(item['name']+'.json')
        if not path.exists():
            failures.append('Missing pass: '+item['name'])
            continue
        report = json.loads(path.read_text())
        rows = [json.loads(line) for line in path.with_suffix('.jsonl').read_text().splitlines()]
        try:
            M.checked_pass(report, rows, case=item['case'], split=plan['split'], probes=item['probes'],
                           regime=item['regime'], expected_ids=plan['query_ids'])
            if report.get('native_sha256') != plan['variants'][item['variant']]['native_sha256']:
                raise ValueError('Pass used a different binary')
            if report.get('plan_sha256') != M.digest(plan_path):
                raise ValueError('Pass used a different plan')
            for row in rows:
                key = (item['case'], row['query_id'])
                if key in references:
                    compare_rows(references[key], row)
                    compared += 1
                else:
                    if item['variant'] != 'baseline':
                        raise ValueError('Baseline must precede candidate')
                    references[key] = row
        except (ValueError, KeyError) as error:
            failures.append(item['name']+': '+str(error))
        group = '/'.join((item['case'],item['regime'],item['variant']))
        grouped.setdefault(group, []).extend(rows)
        reports[item['name']] = report
    aggregates = {key:F.aggregate(rows) for key,rows in grouped.items()}
    comparisons = {}
    for case in plan['cases']:
        for regime in ('retained','evicted'):
            baseline = aggregates.get('/'.join((case,regime,'baseline')))
            candidate = aggregates.get('/'.join((case,regime,'candidate')))
            if baseline is None or candidate is None:
                continue
            gains = {}
            for metric in ('latency_ms','text_ms','vector_ms','physical_read_bytes'):
                gains[metric] = {}
                for stat in ('p50','p95','mean'):
                    old, new = baseline[metric][stat], candidate[metric][stat]
                    gains[metric][stat] = dict(baseline=old,candidate=new,
                        speedup=old/new if old and new else None,
                        reduction=(old-new)/old if old and new is not None else None)
            comparisons[case+'/'+regime] = gains
    opening = {name:dict(opening=report['opening'],
                maxrss=max(report[key]['maxrss_bytes'] for key in ('before_open','after_open','after_queries','after_close')),
                cgroup_peak=max(int(report[key]['memory.peak']) for key in ('before_open','after_open','after_queries','after_close')))
               for name,report in reports.items()}
    result = dict(verified=not failures and len(reports)==len(plan['schedule']), failures=failures,
        phase=plan['phase'], plan_sha256=M.digest(plan_path), passes=len(reports),
        searches=sum(len(rows) for rows in grouped.values()), exact_repeated_comparisons=compared,
        validation=aggregates, comparisons=comparisons, opening=opening,
        notes=['Exactness includes all lexical/dense/fused IDs and scores, not only recall averages.',
               'All started queries and outliers are retained. Lexical timeouts/errors censor total latency.',
               'No gain estimate for cold metadata-only or different datasets/hardware is implied.'])
    M.save(output/'summary.json', result)
    return result


def run(plan_path):
    sys.path.insert(0, str(HERE.parent/'residual_cascade'))
    from measure_category_speed import idle_snapshot, monitored_run
    plan_path = Path(plan_path).resolve()
    plan = json.loads(plan_path.read_text())
    if plan.get('kind') != 'Frozen filtered hybrid lossless A/B' or plan.get('retune') is not False:
        raise ValueError('Expected a frozen A/B plan')
    output = Path(plan['output'])
    verify(plan)
    if any((output/(item['name']+suffix)).exists() for item in plan['schedule'] for suffix in ('.json','.jsonl')):
        raise FileExistsError('A/B output already has measurements; never silently rerun/overwrite')
    completed, samples, snapshots = [], [], []
    with (output/'controller.lock').open('a+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        plan_sha256 = M.digest(plan_path)
        token = plan_sha256[:10]
        try:
            for item in plan['schedule']:
                if M.digest(plan_path) != plan_sha256:
                    raise RuntimeError('Frozen A/B plan changed')
                verify(plan)
                snapshots.append(dict(name=item['name'],**idle_snapshot()))
                M.save(output/'progress.json',dict(state='running', completed=completed, **item))
                root = Path(plan['variants'][item['variant']]['root'])
                command = ['systemd-run','--user','--wait','--pipe','--collect',
                    '--unit=fission-filter-ab-'+token+'-'+item['name'],
                    '-p',f'MemoryMax={M.MEMORY_LIMIT}','-p','MemorySwapMax=0','-p',f'AllowedCPUs={M.CPU}',
                    '-p','RuntimeMaxSec=3600','--working-directory='+str(root),
                    '/usr/bin/env','PYTHONDONTWRITEBYTECODE=1','OPENBLAS_NUM_THREADS=1','OMP_NUM_THREADS=1',
                    '/usr/bin/python3','-u',str(root/'experiments/lexical_cascade/bench_filter_ab.py'),
                    '--plan',str(plan_path),'--name',item['name']]
                monitored_run(command,item['name'],samples)
                snapshots.append(dict(name=item['name']+'-after',**idle_snapshot()))
                if M.digest(plan_path) != plan_sha256:
                    raise RuntimeError('Frozen A/B plan changed')
                verify(plan)
                completed.append(item['name'])
                M.save(output/'activity.json',samples)
                M.save(output/'snapshots.json',snapshots)
            result = summarize(plan_path)
            if not result['verified']:
                raise RuntimeError(result['failures'])
            M.save(output/'progress.json',dict(state='complete_verified',completed=completed,
                searches=result['searches'],exact_repeated_comparisons=result['exact_repeated_comparisons']))
        except BaseException as error:
            M.save(output/'progress.json',dict(state='failed',completed=completed,error=repr(error)))
            raise
        finally:
            M.save(output/'activity.json',samples)
            M.save(output/'snapshots.json',snapshots)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    sub=parser.add_subparsers(dest='action',required=True)
    prep=sub.add_parser('prepare')
    for name in ('study','output','native-library'):
        prep.add_argument('--'+name,type=Path,required=True)
    prep.add_argument('--phase',choices=('pilot','validation'),required=True)
    prep.add_argument('--cases',nargs='+',choices=M.CASES)
    for action in ('run','summarize'):
        child=sub.add_parser(action);child.add_argument('--plan',type=Path,required=True)
    args=parser.parse_args()
    for key,value in vars(args).items():
        if isinstance(value,Path):setattr(args,key,value.resolve())
    if args.action=='prepare':prepare(args)
    elif args.action=='run':run(args.plan)
    else:
        result=summarize(args.plan)
        print(json.dumps(dict(verified=result['verified'],passes=result['passes'],searches=result['searches'],failures=result['failures'])))


if __name__=='__main__':
    main()
