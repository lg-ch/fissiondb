#!/usr/bin/env python3
"""Explicit controller for the aligned1M hybrid benchmark; no implicit launch.

It freezes libraries and scripts, prepares an exact finite-window oracle,
calibrates only16queries, then runs all64validation queries in ABBA order.
Each worker is isolated in its own1GB/no-swap cgroup onCPU17.
"""
import argparse
import fcntl
import json
from pathlib import Path
import shutil
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE.parent/'residual_cascade'))
from measure_category_speed import idle_snapshot, monitored_run
from bench_hybrid import (MEMORY_LIMIT, CACHE_BYTES, digest, identity, exclusive,
                          save, summarize, inputs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--study', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True, help='Fresh exclusive output directory')
    parser.add_argument('--native-library', type=Path, required=True)
    parser.add_argument('--cascade-library', type=Path, required=True)
    parser.add_argument('--lexical-truth', type=Path)
    parser.add_argument('--regimes', choices=('retained', 'evicted'), nargs='+', default=['retained', 'evicted'])
    parser.add_argument('--lexical-windows', type=int, nargs='+', default=[100, 50, 20])
    args = parser.parse_args()
    for name in ('study', 'output', 'native_library', 'cascade_library', 'lexical_truth'):
        value = getattr(args, name)
        if value is not None:
            setattr(args, name, value.resolve())
    if len(set(args.regimes)) != len(args.regimes):
        parser.error('Cache regimes must be unique')
    if (100 not in args.lexical_windows or len(set(args.lexical_windows)) != len(args.lexical_windows)
            or any(v not in (20, 50, 100) for v in args.lexical_windows)):
        parser.error('Calibration requires100/100and optionally50/100,20/100')
    initial = idle_snapshot()
    args.output.mkdir(parents=True, exist_ok=False)
    with (args.output/'controller.lock').open('x+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        native = args.output/'bmw-native.so'
        cascade = args.output/'cascade256.so'
        shutil.copy2(args.native_library, native)
        shutil.copy2(args.cascade_library, cascade)
        dependencies = [ROOT/name for name in (
            'src/text_bmw_native.c', 'scripts/fissiondb/_text_bmw_native.py',
            'scripts/fissiondb/_text_bmw.py', 'scripts/fissiondb/text.py',
            'scripts/fissiondb/_ordered_meta.py', 'scripts/fissiondb/metatypes.py',
            'scripts/fissiondb/__init__.py', 'experiments/lexical_cascade/bench_hybrid.py',
            'experiments/lexical_cascade/measure_hybrid.py',
            'experiments/residual_cascade/hybrid_api.py',
            'experiments/residual_cascade/range_api.py',
            'experiments/residual_cascade/static_cascade.c',
            'experiments/residual_cascade/residual_cascade.c',
            'experiments/residual_cascade/run.py',
            'experiments/residual_cascade/category_run.py',
            'experiments/residual_cascade/measure_category_speed.py')]
        dependencies += list((HERE.parent/'residual_cascade').glob('static_*.inc'))
        dependencies += [args.study/name for name in ('panel.json', 'report.json', 'dense-truth.npz', 'dense-truth.json')]
        dependencies += [native, cascade, args.native_library, args.cascade_library]
        if args.lexical_truth:
            dependencies.append(args.lexical_truth)
        frozen = {str(path): digest(path) for path in dependencies}
        source = {str(path): identity(path) for path in inputs(args.study)}
        exclusive(args.output/'plan.json', dict(study=str(args.study), source=source,
            frozen_sha256=frozen, initial_state=initial, cpu=17, memory_max=MEMORY_LIMIT,
            swap_max=0, sqlite_cache_bytes=CACHE_BYTES, readers=4,
            lexical_windows=args.lexical_windows, vector_window=100, rank_constant=60,
            probes=[768, 1536, 3072, 6144, 12288], pool=4000, rerank=400,
            calibration_queries=16, validation_queries=64, calibration_target=.98,
            regimes=args.regimes, oracle='FTS5top100 + exhaustive dense top100, RRF60 top10',
            notes=['No held-out query changes calibration or is excluded for high latency.',
                   '100/100baseline is always validated, even if calibration target cannot be reached.',
                   'The fastest eligible asymmetric calibration configuration is validated in addition.',
                   'Validation order is baseline/alternative/alternative/baseline in each cache regime.',
                   'Asymmetric configurations may choose different probes: report both settings.',
                   'Each worker starts with private-file DONTNEED; retained is not fully warm.',
                   'The1GB cap includes engine processes and their file cache; the external read-only controller is not in that cgroup.']))
        completed, samples, snapshots, validation = [], [], [], []

        def check_frozen():
            if any(digest(Path(path)) != value for path, value in frozen.items()):
                raise RuntimeError('A frozen library, script, panel or truth changed')
            if {path: identity(path) for path in source} != source:
                raise RuntimeError('A source corpus file changed')

        def execute(name, action, extra):
            check_frozen()
            snapshots.append(dict(name=name, **idle_snapshot()))
            save(args.output/'progress.json', dict(state='running', name=name, completed=completed))
            command = ['systemd-run', '--user', '--wait', '--pipe', '--collect',
                '--unit=fission-hybrid-'+name, '-p', f'MemoryMax={MEMORY_LIMIT}',
                '-p', 'MemorySwapMax=0', '-p', 'AllowedCPUs=17', '-p', 'RuntimeMaxSec=1800',
                '--working-directory='+str(ROOT), '/usr/bin/python3', '-u',
                str(HERE/'bench_hybrid.py'), action, '--study', str(args.study),
                '--output', str(args.output), '--cpu', '17', *extra]
            monitored_run(command, name, samples)
            snapshots.append(dict(name=name+'-after', **idle_snapshot()))
            completed.append(name)
            save(args.output/'activity.json', samples)
            save(args.output/'snapshots.json', snapshots)

        try:
            reference_options = ['--lexical-truth', str(args.lexical_truth)] if args.lexical_truth else []
            execute('reference', 'reference', reference_options)
            common = ['--native-library', str(native), '--cascade-library', str(cascade)]
            execute('calibration', 'calibrate', common+['--name', 'calibration', '--lexical-windows',
                                                       *map(str, args.lexical_windows)])
            calibration = json.loads((args.output/'calibration.json').read_text())
            order = ['baseline', 'alternative', 'alternative', 'baseline'] if calibration['selection']['alternative'] else ['baseline', 'baseline']
            schedule = [dict(name=f'{regime}-{i}-{setting}', regime=regime, setting=setting,
                             **calibration['selection'][setting])
                        for regime in args.regimes for i, setting in enumerate(order)]
            exclusive(args.output/'validation-plan.json', dict(schedule=schedule,
                calibration_sha256=digest(args.output/'calibration.json'),
                selection=calibration['selection'], target_met=calibration['calibration_target_met']))
            for entry in schedule:
                execute(entry['name'], 'validate', common+['--name', entry['name'], '--setting', entry['setting'],
                                                          '--regime', entry['regime']])
                validation.append(entry['name'])
            check_frozen()
            checked = {path: dict(expected=value, actual=digest(Path(path))) for path, value in frozen.items()}
            exclusive(args.output/'final-hashes.json', checked)
            result = summarize(args.output, validation)
            exclusive(args.output/'summary.json', result)
            if not result['verified']:
                raise RuntimeError('Hybrid verification failed: '+repr(result['failures']))
            save(args.output/'progress.json', dict(state='complete_verified', completed=completed,
                calibration_target_met=result['calibration']['target_met'],
                selection=result['calibration']['selection']))
            print(json.dumps(result, indent=2), flush=True)
        except BaseException as error:
            save(args.output/'progress.json', dict(state='failed', error=repr(error), completed=completed))
            raise
        finally:
            save(args.output/'activity.json', samples)
            save(args.output/'snapshots.json', snapshots)


if __name__ == '__main__':
    main()
