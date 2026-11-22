#!/usr/bin/env python3
"""Calibration-only recovery after the fixed400-rerank experiment missed target.

This controller never reads validation results to select a configuration and
never launches a validation search. A new, disjoint holdout must follow freezing.
"""
import argparse
import fcntl
import json
from pathlib import Path
import shutil
import statistics
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE.parent/'residual_cascade'))
from measure_category_speed import idle_snapshot, monitored_run
from bench_hybrid import (digest, identity, exclusive, save, rrf_reference,
                          recall, inputs, MEMORY_LIMIT, TARGET)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--study', type=Path, required=True)
    parser.add_argument('--previous', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--budgets', nargs='+', default=['8000:1000', '16000:2000'],
                        help='Ordered pool:rerank budgets; every budget uses6144/12288probes')
    parser.add_argument('--prior-recovery', type=Path)
    parser.add_argument('--probes', type=int, nargs='+', default=[6144, 12288])
    parser.add_argument('--skip-lower-probe', action='store_true')
    args = parser.parse_args()
    for key in ('study', 'previous', 'output'):
        setattr(args, key, getattr(args, key).resolve())
    budgets = [tuple(map(int, value.split(':'))) for value in args.budgets]
    if (any(len(value) != 2 or not 100 <= value[1] <= 1_000_000
            or not 2*value[1] <= value[0] <= 10_000_000 for value in budgets)
            or len(set(budgets)) != len(budgets)):
        parser.error('Invalid pool:rerank calibration budgets')
    if not args.probes or args.probes != sorted(set(args.probes)) or any(not 1 <= p <= 200000 for p in args.probes):
        parser.error('Probe budgets must be unique, increasing and within1..200000')
    if args.prior_recovery:
        args.prior_recovery = args.prior_recovery.resolve()
        prior = json.loads(args.prior_recovery.read_text())
        if not prior['calibration_only'] or prior['validation_searches'] != 0:
            raise ValueError('Prior recovery must contain calibration-only evidence')
    initial = idle_snapshot()
    old = json.loads((args.previous/'calibration.json').read_text())
    if old['split'] != 'calibration' or old['queries'] != 16 or old['calibration_target_met']:
        raise ValueError('Recovery expects the failed16-query calibration, not validation-driven tuning')
    reference = json.loads((args.previous/'reference.json').read_text())
    calibration = [row for row in reference['queries'] if row['split'] == 'calibration']
    if len(calibration) != 16:
        raise ValueError('Wrong calibration panel')
    ceilings = {window: [recall(rrf_reference(row['lexical']['ids'][:window], row['dense']['ids'])[0],
                               row['rrf']['ids']) for row in calibration] for window in (100, 50, 20)}
    args.output.mkdir(parents=True, exist_ok=False)
    with (args.output/'controller.lock').open('x+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        native, cascade = args.output/'bmw-native.so', args.output/'cascade256.so'
        shutil.copy2(args.previous/'bmw-native.so', native)
        shutil.copy2(args.previous/'cascade256.so', cascade)
        dependencies = [ROOT/name for name in (
            'scripts/fissiondb/text.py', 'scripts/fissiondb/_text_bmw.py',
            'scripts/fissiondb/_text_bmw_native.py', 'scripts/fissiondb/_ordered_meta.py',
            'experiments/residual_cascade/hybrid_api.py', 'experiments/residual_cascade/range_api.py',
            'experiments/lexical_cascade/bench_hybrid.py', 'experiments/lexical_cascade/calibrate_recovery.py')]
        dependencies += [native, cascade, args.previous/'reference.json', args.previous/'calibration.json']
        if args.prior_recovery:
            dependencies.append(args.prior_recovery)
        frozen = {str(path): digest(path) for path in dependencies}
        snapshot = args.output/'source-snapshot'
        snapshot.mkdir()
        for path in dependencies:
            if path.is_relative_to(ROOT):
                destination = snapshot/path.relative_to(ROOT)
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, destination)
                if digest(destination) != frozen[str(path)]:
                    raise RuntimeError('Source snapshot copy failed')
        exclusive(snapshot/'manifest.json', dict(original_sha256=frozen))
        source = {str(path): identity(path) for path in inputs(args.study)}
        exclusive(args.output/'plan.json', dict(initial_state=initial, source=source,
            frozen_sha256=frozen, calibration_queries=[row['id'] for row in calibration],
            previous_attempt=dict(pool=old['pool'], rerank=old['rerank'], target_met=False,
                                  selection=old['selection']),
            exact_short_window_rrf={str(k): dict(mean=statistics.mean(v), per_query=v) for k, v in ceilings.items()},
            grid=[dict(pool=pool, rerank=rerank, probes=args.probes) for pool, rerank in budgets],
            prior_recovery=str(args.prior_recovery) if args.prior_recovery else None,
            lower_probe_rule='Disabled: exact declared grid only.' if args.skip_lower_probe else 'Also test3072for each budget that reaches target.',
            selection_rule='Among qualifying calibration configurations, prefer smaller pool, then fewer probes.',
            cpu=17, memory_max=MEMORY_LIMIT, swap_max=0, rank_window=100, lexical_window=100,
            notes=['No validation query is executed or used for selection.',
                   'The previous400/4000result remains preserved as a technically verified but quality-insufficient attempt.',
                   'Exact shortened-window scores are not absolute upper bounds on accidental ANN errors.',
                   'Latency calibration uses the original SQLite layout and does not forecast a compact layout.',
                   'A disjoint fresh64-query holdout must be generated only after the configuration is frozen.']))
        completed, samples, snapshots, reports = [], [], [], []

        def execute(pool, rerank, probes):
            name = f'pool{pool}-rr{rerank}-probes'+('-'.join(map(str, probes)))
            snapshots.append(dict(name=name, **idle_snapshot()))
            if any(digest(Path(path)) != value for path, value in frozen.items()):
                raise RuntimeError('Frozen calibration code changed')
            if {path: identity(path) for path in source} != source:
                raise RuntimeError('Frozen calibration corpus changed')
            directory = args.output/name
            directory.mkdir(exist_ok=False)
            shutil.copy2(args.previous/'reference.json', directory/'reference.json')
            save(args.output/'progress.json', dict(state='running', name=name, completed=completed))
            command = ['systemd-run', '--user', '--wait', '--pipe', '--collect',
                '--unit=fission-hybrid-cal-'+name, '-p', f'MemoryMax={MEMORY_LIMIT}',
                '-p', 'MemorySwapMax=0', '-p', 'AllowedCPUs=17', '-p', 'RuntimeMaxSec=1800',
                '--working-directory='+str(ROOT), '/usr/bin/python3', '-u', str(HERE/'bench_hybrid.py'),
                'calibrate', '--study', str(args.study), '--output', str(directory),
                '--native-library', str(native), '--cascade-library', str(cascade),
                '--name', 'calibration', '--lexical-windows', '100', '--pool', str(pool),
                '--rerank', str(rerank), '--probes', *map(str, probes), '--all-probes']
            monitored_run(command, name, samples)
            snapshots.append(dict(name=name+'-after', **idle_snapshot()))
            report = json.loads((directory/'calibration.json').read_text())
            reports.append(dict(name=name, report=report))
            completed.append(name)
            save(args.output/'activity.json', samples)
            save(args.output/'snapshots.json', snapshots)
            return report

        try:
            for pool, rerank in budgets:
                report = execute(pool, rerank, args.probes)
                if not args.skip_lower_probe and 3072 not in args.probes and any(row['rrf_recall_at_10']['mean'] >= TARGET for row in report['attempts']):
                    execute(pool, rerank, [3072])
            attempts = [dict(row, run=report['name']) for report in reports for row in report['report']['attempts']]
            eligible = [row for row in attempts if row['rrf_recall_at_10']['mean'] >= TARGET]
            chosen = min(eligible, key=lambda row: (row['pool'], row['probes'], row['rerank'])) if eligible else None
            selection = None if chosen is None else {key: chosen[key] for key in ('pool', 'rerank', 'probes', 'lexical_window')}
            if selection:
                selection.update(vector_window=100, rank_constant=60, top_k=10)
            checked = {path: dict(expected=value, actual=digest(Path(path))) for path, value in frozen.items()}
            if any(v['expected'] != v['actual'] for v in checked.values()) or {path: identity(path) for path in source} != source:
                raise RuntimeError('Frozen recovery inputs changed')
            exclusive(args.output/'final-hashes.json', checked)
            exclusive(args.output/'summary.json', dict(complete=True, calibration_only=True,
                calibration_queries=16, validation_searches=0, target=TARGET, target_met=selection is not None,
                selection=selection, attempts=attempts, source_unchanged=True,
                note='No final quality claim: selected configuration still requires a new disjoint holdout.'))
            save(args.output/'progress.json', dict(state='complete', completed=completed, selection=selection))
            print(json.dumps(dict(selection=selection, target_met=selection is not None)), flush=True)
        except BaseException as error:
            save(args.output/'progress.json', dict(state='failed', completed=completed, error=repr(error)))
            raise
        finally:
            save(args.output/'activity.json', samples)
            save(args.output/'snapshots.json', snapshots)


if __name__ == '__main__':
    main()
