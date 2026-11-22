#!/usr/bin/env python3
"""Explicit bounded controller for filtered BM25 + immutable-cascade retrieval.

Only calibration queries choose probes. Every started pass keeps all queries,
including lexical timeouts. Pathological calibration cases remain visible as
unvalidated; they never disappear into a successful aggregate.
"""
import argparse
import fcntl
import hashlib
import json
import math
from pathlib import Path
import shutil
import statistics
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
CASES = ('unfiltered', 'cat50', 'cat1', 'date1', 'date01', 'cat_and_date')
PROBES = (24576, 49152, 98304, 200000)
BASELINE = PROBES[0]
TARGET = .98
MEMORY_LIMIT = 1_000_000_000
CPU = 17
POOL, RERANK, WINDOW = 16000, 2000, 100


def digest(path):
    value = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024*1024), b''):
            value.update(block)
    return value.hexdigest()


def identity(path):
    stat = Path(path).stat()
    return dict(device=stat.st_dev, inode=stat.st_ino, size=stat.st_size, mtime_ns=stat.st_mtime_ns)


def checked_libraries(preparation, native, cascade):
    for name, path in (('bmw-native.so', native), ('cascade256.so', cascade)):
        if preparation['libraries'].get(name) != digest(path):
            raise ValueError('Benchmark library differs from metadata preparation: '+name)


def save(path, value, *, exclusive=False):
    path = Path(path)
    if exclusive:
        with path.open('x') as stream:
            json.dump(value, stream, indent=2, allow_nan=False)
            stream.write('\n')
    else:
        temporary = path.with_suffix(path.suffix+'.tmp')
        temporary.write_text(json.dumps(value, indent=2, allow_nan=False)+'\n')
        temporary.replace(path)


def query_ids(panel, split):
    rows = panel.get('queries', [])
    if len(rows) != 80 or len({r['id'] for r in rows}) != 80:
        raise ValueError('Expected the fixed 80-query panel')
    selected = [str(r['id']) for r in rows if r['split'] == split]
    if len(selected) != (16 if split == 'calibration' else 64):
        raise ValueError('Expected 16 calibration and 64 validation queries')
    return selected


def checked_memory(memory):
    events = dict(line.split() for line in memory['memory.events'].splitlines())
    limit = int(memory['memory.max'])
    if (not 990_000_000 <= limit <= MEMORY_LIMIT or int(memory['memory.peak']) > limit
            or memory['memory.swap.max'] != '0' or int(events['oom']) or int(events['oom_kill'])):
        raise ValueError('Worker memory/swap/OOM limits violated')


def checked_pass(report, rows, *, case, split, probes, regime, expected_ids):
    """Validate the entire pass before making any calibration decision."""
    if case not in CASES or probes not in PROBES:
        raise ValueError('Unknown fixed case/probe budget')
    ids = [str(row['query_id']) for row in rows]
    if len(ids) != len(expected_ids) or len(set(ids)) != len(ids) or set(ids) != set(expected_ids):
        raise ValueError('Incomplete, duplicated or changed query panel')
    statuses = [row['status'] for row in rows]
    if any(status not in ('ok', 'timeout', 'error') for status in statuses):
        raise ValueError('Unknown query status')
    for ordinal, row in enumerate(rows):
        if (row.get('ordinal') != ordinal or row.get('split') != split or row.get('regime') != regime
                or row.get('case') != case or row.get('probes') != probes):
            raise ValueError('Query order or frozen pass configuration changed')
        checked_memory(row['resources'])
        if row['status'] == 'ok':
            if not all(row.get(key) is True for key in ('lexical_exact', 'fusion_exact', 'filter_exact')):
                raise ValueError('Successful query failed exactness/filter checks')
            quality = row.get('rrf_recall_at_10')
            if not isinstance(quality, (int, float)) or not math.isfinite(quality) or not 0 <= quality <= 1:
                raise ValueError('Invalid per-query RRF agreement')
    if (report.get('case') != case or report.get('split') != split
            or report.get('probes') != probes or report.get('queries') != len(expected_ids)):
        raise ValueError('Report panel/configuration differs from the requested pass')
    if report.get('affinity') != [CPU] or report.get('source_unchanged') is not True:
        raise ValueError('Worker affinity or source identity check failed')
    for key in ('before_open', 'after_open', 'after_queries', 'after_close'):
        checked_memory(report[key])
    eviction = report['opening']['initial_eviction_seconds']
    if not isinstance(eviction, (int, float)) or not math.isfinite(eviction) or eviction < 0:
        raise ValueError('Missing initial cache eviction')
    descriptors = report['direct_descriptors']
    if (report.get('vector_io') != 'direct' or len(descriptors) != 3
            or any(not group for group in descriptors.values())
            or any(not entry['direct'] or not entry['read_only']
                   for group in descriptors.values() for entry in group)):
        raise ValueError('Vector files must use read-only O_DIRECT')
    if (report.get('metadata_io') != 'buffered-asynchronous' or len(report['metadata_columns']) != 3
            or any(column.get('direct') is not False for column in report['metadata_columns'].values())):
        raise ValueError('All three metadata columns must use buffered asynchronous IO')
    counts = dict(completed=statuses.count('ok'), timeouts=statuses.count('timeout'), errors=statuses.count('error'))
    result = report['result']
    if any(result.get(key) != count for key, count in counts.items()):
        raise ValueError('Report counters differ from raw observations')
    quality = result['all_queries_rrf_recall_at_10']['mean']
    if not isinstance(quality, (int, float)) or not math.isfinite(quality) or not 0 <= quality <= 1:
        raise ValueError('Invalid all-query RRF agreement')
    raw_quality = statistics.mean(row['rrf_recall_at_10'] if row['status'] == 'ok' else 0.0 for row in rows)
    if quality != raw_quality:
        raise ValueError('All-query quality differs from raw observations including censored failures')
    successful = result['rrf_recall_at_10']['mean']
    if counts['completed'] and (not isinstance(successful, (int, float))
            or not math.isfinite(successful) or not 0 <= successful <= 1):
        raise ValueError('Invalid completed-query RRF agreement')
    if counts['completed']:
        if successful != statistics.mean(row['rrf_recall_at_10'] for row in rows if row['status'] == 'ok'):
            raise ValueError('Completed-query quality differs from raw observations')
        if not all(result.get(key) is True for key in ('lexical_all_exact', 'fusion_all_exact', 'filter_all_exact')):
            raise ValueError('Report exactness differs from successful observations')
    if not counts['timeouts'] and not counts['errors'] and successful != quality:
        raise ValueError('Uncensored quality aggregates disagree')
    return dict(**counts, quality=quality)


def decision(case, checks, probes):
    """Never select a later probe budget to hide lexical censoring or errors."""
    if checks['errors']:
        return dict(stop=True, validate=False, status='unsupported_calibration', target_met=False)
    if checks['timeouts']:
        return dict(stop=True, validate=checks['timeouts'] < 4,
                    status='censored_calibration' if checks['timeouts'] >= 4 else 'partial_calibration', target_met=False)
    reached = checks['completed'] == 16 and checks['quality'] >= TARGET
    return dict(stop=reached or probes == PROBES[-1] or case == 'unfiltered', validate=True,
                status='calibrated' if reached else 'target_not_met', target_met=reached)


def select_case(attempts):
    if not attempts or not attempts[-1]['stop']:
        raise ValueError('Selection requires a completed calibration decision')
    final = attempts[-1]
    chosen = attempts[0] if final['timeouts'] or final['errors'] else final
    return dict(probes=chosen['probes'], pool=POOL, rerank=RERANK,
        lexical_window=WINDOW, vector_window=WINDOW, rank_constant=60, top_k=10,
        target=TARGET, target_met=final['target_met'], calibration_quality=chosen['quality'],
        calibration_report=chosen['report'], calibration_report_sha256=chosen['report_sha256'],
        status=final['status'], validate=final['validate'], censoring_report=final['report'])


def validation_schedule(selections):
    """Two retained and two evicted passes per eligible case; alternating order."""
    if set(selections) != set(CASES):
        raise ValueError('Every case must remain present in the calibration record')
    schedule = []
    for wave, regime in enumerate(('retained', 'evicted', 'evicted', 'retained')):
        order = CASES if wave % 2 == 0 else tuple(reversed(CASES))
        for case in order:
            selected = selections[case]
            if not selected['validate']:
                continue
            schedule.append(dict(name=f'validation-{wave}-{case}-{regime}', case=case,
                                 probes=selected['probes'], regime=regime, wave=wave))
    return schedule


def input_files(study, preparation):
    files = [study/name for name in ('report.json', 'fields.json', 'cases.json', 'panel.json',
        'truth/reference.json', 'truth/dense-truth.npz', 'truth/dense-truth.json',
        'base.f16bin', 'cascade256-subset/meta.bin', 'cascade256-subset/prefix.bin', 'cascade256-subset/suffix.bin')]
    files.append(Path(preparation['database']['path']))
    for column in preparation['columns'].values():
        for key in ('raw_values', 'raw_validity', 'native_path'):
            if column.get(key):
                files.append(Path(column[key]))
    if preparation.get('pages'):
        files.append(Path(preparation['pages']))
    result = list(dict.fromkeys(path.resolve(strict=True) for path in files))
    if any(not path.is_file() for path in result):
        raise ValueError('Expected regular frozen input files')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('study', 'output', 'native-library', 'cascade-library'):
        parser.add_argument('--'+name, type=Path, required=True)
    args = parser.parse_args()
    for name, value in vars(args).items():
        setattr(args, name, value.resolve())
    sys.path.insert(0, str(HERE.parent/'residual_cascade'))
    from measure_category_speed import idle_snapshot, monitored_run
    from prepare_filtered import validate_preparation
    initial = idle_snapshot()
    validate_preparation(args.study, verify_hashes=True)
    preparation = json.loads((args.study/'report.json').read_text())
    checked_libraries(preparation, args.native_library, args.cascade_library)
    if not preparation.get('pages'):
        raise ValueError('Prepared prefix-page sidecar is required')
    panel = json.loads((args.study/'panel.json').read_text())
    cal_ids, val_ids = query_ids(panel, 'calibration'), query_ids(panel, 'validation')
    case_data = json.loads((args.study/'cases.json').read_text())
    if [row['id'] for row in case_data['cases']] != list(CASES):
        raise ValueError('Unexpected fixed six-case panel')
    truth = json.loads((args.study/'truth/reference.json').read_text())
    if not truth.get('verified') or not truth.get('complete'):
        raise ValueError('Filtered truth is incomplete or unverified; no measurements may start')
    sources = {str(path): identity(path) for path in input_files(args.study, preparation)}
    args.output.mkdir(parents=True, exist_ok=False)
    with (args.output/'controller.lock').open('x+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        native, cascade = args.output/'bmw-native.so', args.output/'cascade256.so'
        shutil.copy2(args.native_library, native)
        shutil.copy2(args.cascade_library, cascade)
        checked_libraries(preparation, native, cascade)
        dependencies = [ROOT/name for name in (
            'scripts/fissiondb/text.py', 'scripts/fissiondb/_text_bmw.py', 'scripts/fissiondb/_text_bmw_native.py',
            'scripts/fissiondb/_ordered_meta.py', 'scripts/fissiondb/metatypes.py', 'scripts/fissiondb/__init__.py',
            'src/text_bmw_native.c', 'experiments/residual_cascade/hybrid_api.py', 'experiments/residual_cascade/range_api.py',
            'experiments/residual_cascade/run.py', 'experiments/residual_cascade/category_run.py',
            'experiments/residual_cascade/category_truth.py',
            'experiments/residual_cascade/measure_category_speed.py', 'experiments/residual_cascade/static_cascade.c',
            'experiments/residual_cascade/residual_cascade.c', 'experiments/lexical_cascade/bench_hybrid.py',
            'experiments/lexical_cascade/bench_filtered.py', 'experiments/lexical_cascade/measure_filtered.py',
            'experiments/lexical_cascade/prepare_filtered.py', 'experiments/lexical_cascade/filtered_truth.py',
            'experiments/lexical_cascade/compact_payloads.py', 'experiments/lexical_cascade/summarize_filtered.py',
            'experiments/lexical_cascade/test_measure_filtered.py', 'experiments/lexical_cascade/test_bench_filtered.py')]
        dependencies += list((HERE.parent/'residual_cascade').glob('static_*.inc'))
        dependencies += [native, cascade, args.native_library, args.cascade_library]
        dependencies += [Path(path) for path in sources if Path(path).suffix in ('.json', '.npz')]
        frozen = {str(path): digest(path) for path in dependencies}
        snapshot = args.output/'source-snapshot'
        snapshot.mkdir()
        for path in dependencies:
            if path.is_relative_to(ROOT):
                target = snapshot/path.relative_to(ROOT)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)
                if digest(target) != frozen[str(path)]:
                    raise RuntimeError('Source snapshot differs')
        save(snapshot/'manifest.json', dict(original_sha256=frozen), exclusive=True)
        save(args.output/'plan.json', dict(initial_state=initial, source=sources, frozen_sha256=frozen,
            cases=list(CASES), calibration_ids=cal_ids, validation_ids=val_ids, grid=list(PROBES), baseline=BASELINE,
            memory_max=MEMORY_LIMIT, swap_max=0, cpu=CPU, pool=POOL, rerank=RERANK,
            lexical_window=WINDOW, vector_window=WINDOW, rank_constant=60, top_k=10, target=TARGET,
            calibration_deadline_seconds=10, validation_deadline_seconds=30,
            vector_io='direct', metadata_io='buffered-asynchronous',
            metadata_io_precedents=[
                'docs/validation/cascade-categories-113m-20261119.md:95',
                'docs/validation/cascade-category-speed-113m-20261119.md:63',
                'docs/validation/cascade-ranges-113m-20261122.md:79'],
            notes=['The same16calibration/64validation query panel is replayed with newly frozen synthetic metadata predicates.',
                   'Initial private-file eviction is required in every worker so cache charges belong to its1GBcgroup.',
                   'Vectors/residuals use O_DIRECT. Metadata retain the previously validated buffered asynchronous path.',
                   'Metadata files are initially evicted, then their bounded page cache is reused in both regimes and counted in the cgroup.',
                   'The evicted regime additionally clears lexical caches per query; it does not evict metadata per query.',
                   'Every started pass retains all queries including errors/timeouts. No held-out result chooses a budget.',
                   'A case with at least4/16calibration timeouts or any error remains explicit and is not validated.',
                   'Unfiltered is the fixed24576probe control; only filtered cases may increase probes.']), exclusive=True)
        completed, samples, snapshots, selections, attempts, validation = [], [], [], {}, {}, []

        def check():
            if any(identity(path) != expected for path, expected in sources.items()):
                raise RuntimeError('Frozen input identity changed')
            if any(digest(path) != expected for path, expected in frozen.items()):
                raise RuntimeError('Frozen source, reference, configuration or library changed')

        def execute(action, case, probes, name, regime, configuration=None):
            check()
            snapshots.append(dict(name=name, **idle_snapshot()))
            save(args.output/'progress.json', dict(state='running', name=name, completed=completed,
                blocked_cases={k:v['status'] for k,v in selections.items() if not v['validate']}))
            command = ['systemd-run', '--user', '--wait', '--pipe', '--collect', '--unit='+f'fission-filtered-{name}',
                '-p', f'MemoryMax={MEMORY_LIMIT}', '-p', 'MemorySwapMax=0', '-p', f'AllowedCPUs={CPU}',
                '-p', 'RuntimeMaxSec=3600', '--working-directory='+str(ROOT), '/usr/bin/python3', '-u',
                str(HERE/'bench_filtered.py'), action, '--study', str(args.study), '--output', str(args.output),
                '--case', case, '--name', name, '--native-library', str(native), '--cascade-library', str(cascade),
                '--probes', str(probes), '--regime', regime, '--lexical-timeout', '10' if action == 'calibrate' else '30']
            if configuration is not None:
                command += ['--configuration', str(configuration)]
            monitored_run(command, name, samples)
            snapshots.append(dict(name=name+'-after', **idle_snapshot()))
            check()
            report_path = args.output/(name+'.json')
            report = json.loads(report_path.read_text())
            rows = [json.loads(line) for line in (args.output/(name+'.jsonl')).read_text().splitlines()]
            checked = checked_pass(report, rows, case=case, split='calibration' if action == 'calibrate' else 'validation',
                probes=probes, regime=regime, expected_ids=cal_ids if action == 'calibrate' else val_ids)
            completed.append(name)
            save(args.output/'activity.json', samples)
            save(args.output/'snapshots.json', snapshots)
            return report, checked, report_path

        try:
            for case in CASES:
                attempts[case] = []
                for probes in PROBES:
                    name = f'calibration-{case}-{probes}'
                    report, checked, path = execute('calibrate', case, probes, name, 'retained')
                    verdict = decision(case, checked, probes)
                    attempts[case].append(dict(probes=probes, report=str(path), report_sha256=digest(path),
                                               **checked, **verdict))
                    if not verdict['stop']:
                        continue
                    # A timeout/error cannot be fixed by scanning more vector cells.
                    selections[case] = select_case(attempts[case])
                    if not verdict['validate']:
                        print(json.dumps(dict(event='validation_blocked', case=case, reason=verdict['status'],
                            timeouts=checked['timeouts'], errors=checked['errors'], requires_scope_decision=True)), flush=True)
                    break
            configuration = args.output/'configuration.json'
            config = dict(complete=True, calibration_only=True, validation_searches=0, selections=selections,
                native_sha256=digest(native), cascade_sha256=digest(cascade), attempts=attempts,
                cases=list(CASES), study=str(args.study), panel_sha256=digest(args.study/'panel.json'),
                cases_sha256=digest(args.study/'cases.json'), truth_sha256=digest(args.study/'truth/reference.json'))
            save(configuration, config, exclusive=True)
            for path in [configuration, *args.output.glob('calibration-*.json'), *args.output.glob('calibration-*.jsonl')]:
                frozen[str(path)] = digest(path)
            schedule = validation_schedule(selections)
            save(args.output/'validation-plan.json', dict(configuration=str(configuration), configuration_sha256=digest(configuration),
                schedule=schedule, not_validated={k:v['status'] for k,v in selections.items() if not v['validate']},
                calibration_artifact_sha256={k:v for k,v in frozen.items() if Path(k).parent == args.output}), exclusive=True)
            for item in schedule:
                report, checked, path = execute('validate', item['case'], item['probes'], item['name'], item['regime'], configuration)
                validation.append(dict(name=item['name'], case=item['case'], regime=item['regime'], probes=item['probes'],
                    report=str(path), report_sha256=digest(path), **checked))
            check()
            save(args.output/'final-hashes.json', {path:dict(expected=value, actual=digest(path)) for path,value in frozen.items()}, exclusive=True)
            missing = {case:value['status'] for case,value in selections.items() if not value['validate']}
            censored = any(row['timeouts'] or row['errors'] for row in validation)
            save(args.output/'controller-summary.json', dict(complete=True, all_cases_validated=not missing,
                source_unchanged=True, selections=selections, not_validated=missing,
                requires_scope_decision=bool(missing), validation_runs=validation,
                searches=sum(row['completed']+row['timeouts']+row['errors'] for row in validation),
                completed=sum(row['completed'] for row in validation), timeouts=sum(row['timeouts'] for row in validation),
                errors=sum(row['errors'] for row in validation)), exclusive=True)
            save(args.output/'progress.json', dict(state='complete_with_censoring' if missing or censored else 'complete',
                completed=completed, not_validated=missing, validation_runs=len(validation),
                configuration_sha256=digest(configuration), requires_scope_decision=bool(missing)))
        except BaseException as error:
            save(args.output/'progress.json', dict(state='failed', error=repr(error), completed=completed,
                                                 selections=selections, attempts=attempts))
            raise
        finally:
            save(args.output/'activity.json', samples)
            save(args.output/'snapshots.json', snapshots)


if __name__ == '__main__':
    main()
