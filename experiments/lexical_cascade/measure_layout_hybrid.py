#!/usr/bin/env python3
"""Run the final fresh-holdout control/compact hybrid ABBA, only when invoked."""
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
import bench_hybrid as B
from bench_layout_hybrid import context, summarize, layout_manifest, checked_configuration


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('study', 'original-study', 'configuration', 'layouts', 'output', 'native-library', 'cascade-library'):
        parser.add_argument('--'+name, type=Path, required=True)
    parser.add_argument('--strict-configuration', type=Path)
    args = parser.parse_args()
    for key, value in vars(args).items():
        if value is not None:
            setattr(args, key, value.resolve())
    initial = idle_snapshot()
    preparation, panel, _, selected, manifest, source = context(args)
    configuration = checked_configuration(args.configuration)
    if B.digest(args.native_library) != configuration['native_sha256'] or B.digest(args.cascade_library) != configuration['cascade_sha256']:
        raise ValueError('Final supplied libraries differ from the calibrated binaries')
    configurations = {'fast': configuration}
    paths = {'fast': args.configuration}
    if args.strict_configuration:
        strict = checked_configuration(args.strict_configuration)
        if any(strict[key] != configuration[key] for key in ('native_sha256', 'cascade_sha256')):
            raise ValueError('Fast and strict configurations must use the same native binaries')
        configurations['strict'], paths['strict'] = strict, args.strict_configuration
    layout_manifest(args.layouts, args.original_study, verify_bytes=True)
    args.output.mkdir(parents=True, exist_ok=False)
    with (args.output/'controller.lock').open('x+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        native, cascade = args.output/'bmw-native.so', args.output/'cascade256.so'
        shutil.copy2(args.native_library, native)
        shutil.copy2(args.cascade_library, cascade)
        dependencies = [ROOT/name for name in (
            'scripts/fissiondb/text.py', 'scripts/fissiondb/_text_bmw.py',
            'scripts/fissiondb/_text_bmw_native.py', 'scripts/fissiondb/_ordered_meta.py',
            'scripts/fissiondb/metatypes.py', 'scripts/fissiondb/__init__.py',
            'src/text_bmw_native.c', 'experiments/residual_cascade/hybrid_api.py',
            'experiments/residual_cascade/range_api.py', 'experiments/residual_cascade/run.py',
            'experiments/residual_cascade/category_run.py',
            'experiments/residual_cascade/measure_category_speed.py',
            'experiments/residual_cascade/static_cascade.c',
            'experiments/residual_cascade/residual_cascade.c',
            'experiments/lexical_cascade/bench_hybrid.py',
            'experiments/lexical_cascade/bench_layout_hybrid.py',
            'experiments/lexical_cascade/measure_layout_hybrid.py')]
        dependencies += list((HERE.parent/'residual_cascade').glob('static_*.inc'))
        dependencies += [native, cascade, args.configuration, args.layouts,
                         Path(configuration['calibration_report']),
                         args.study/'panel.json', args.study/'dense-truth.npz', args.study/'dense-truth.json',
                         args.original_study/'panel.json', args.original_study/'report.json']
        if args.strict_configuration:
            dependencies += [args.strict_configuration, Path(configurations['strict']['calibration_report'])]
        frozen = {str(path): B.digest(path) for path in dependencies}
        snapshot = args.output/'source-snapshot'
        snapshot.mkdir()
        for path in dependencies:
            if path.is_relative_to(ROOT):
                destination = snapshot/path.relative_to(ROOT)
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, destination)
                if B.digest(destination) != frozen[str(path)]:
                    raise RuntimeError('Source snapshot failed')
        B.exclusive(snapshot/'manifest.json', dict(original_sha256=frozen))
        schedule = [dict(name=f'fast-{regime}-{i}-{layout}', layout=layout, regime=regime, setting='fast')
                    for regime in ('retained', 'evicted')
                    for i, layout in enumerate(('control', 'compact', 'compact', 'control'))]
        if args.strict_configuration:
            schedule += [dict(name=f'strict-{regime}-{i}-compact', layout='compact', regime=regime, setting='strict')
                         for regime in ('retained', 'evicted') for i in range(2)]
        B.exclusive(args.output/'plan.json', dict(initial_state=initial, configuration=selected,
            configurations=configurations,
            source=source, frozen_sha256=frozen, schedule=schedule,
            fresh_validation_ids=[query['id'] for query in panel],
            prior_validation_exclusion_checked=True, calibration_identity_checked=True,
            layout_logical_sha256=manifest['logical_sha256'],
            memory_max=B.MEMORY_LIMIT, swap_max=0, cpu=17,
            calibration_target=configuration['target'], calibration_target_met=configuration['target_met'],
            calibration_quality=configuration['calibration_quality'],
            sqlite_cache_bytes=B.CACHE_BYTES, readers=4,
            notes=['Every64-query validation pass runs in full; there is no latency-based or relevance-based exclusion.',
                   'Only physicalSQLpayloadlayout changes betweencontrol andcompact.',
                   'Everyworker starts with private-fileDONTNEED to avoid inherited uncharged cache.',
                   'Retained allows bounded caches to evolve; evicted additionally clearsSQLite/textcache perquery.',
                   'No result changes the frozenconfiguration. BM25exactness andRRFagreement are separate.',
                   'Opening and lexicalwarmup reportedseparately. Source andcopiedlibraries frozen beforemeasurement.']))
        completed, samples, snapshots, validation_names = [], [], [], []

        def check():
            if any(B.digest(Path(path)) != value for path, value in frozen.items()):
                raise RuntimeError('A frozen library/source/panel/configuration changed')
            B.unchanged(source)

        def execute(name, action, extra, setting='fast'):
            check()
            snapshots.append(dict(name=name, **idle_snapshot()))
            B.save(args.output/'progress.json', dict(state='running', name=name, completed=completed))
            command = ['systemd-run', '--user', '--wait', '--pipe', '--collect',
                '--unit=fission-hybrid-layout-'+name, '-p', f'MemoryMax={B.MEMORY_LIMIT}',
                '-p', 'MemorySwapMax=0', '-p', 'AllowedCPUs=17', '-p', 'RuntimeMaxSec=1800',
                '--working-directory='+str(ROOT), '/usr/bin/python3', '-u',
                str(HERE/'bench_layout_hybrid.py'), action,
                '--study', str(args.study), '--original-study', str(args.original_study),
                '--configuration', str(paths[setting]), '--layouts', str(args.layouts),
                '--output', str(args.output), *extra]
            monitored_run(command, name, samples)
            snapshots.append(dict(name=name+'-after', **idle_snapshot()))
            completed.append(name)
            B.save(args.output/'activity.json', samples)
            B.save(args.output/'snapshots.json', snapshots)

        try:
            execute('reference', 'reference', [])
            for entry in schedule:
                execute(entry['name'], 'run', ['--name', entry['name'], '--layout', entry['layout'],
                    '--regime', entry['regime'], '--setting', entry['setting'],
                    '--native-library', str(native), '--cascade-library', str(cascade)], entry['setting'])
                validation_names.append(entry['name'])
            check()
            layout_manifest(args.layouts, args.original_study, verify_bytes=True)
            B.exclusive(args.output/'final-hashes.json',
                {path: dict(expected=value, actual=B.digest(Path(path))) for path, value in frozen.items()})
            result = summarize(args.output, validation_names)
            B.exclusive(args.output/'summary.json', result)
            if not result['verified']:
                raise RuntimeError('Final A/B failedverification: '+repr(result['failures']))
            B.save(args.output/'progress.json', dict(state='complete_verified', completed=completed,
                searches=result['searches'], configuration=selected))
            print(json.dumps(result, indent=2), flush=True)
        except BaseException as error:
            B.save(args.output/'progress.json', dict(state='failed', completed=completed, error=repr(error)))
            raise
        finally:
            B.save(args.output/'activity.json', samples)
            B.save(args.output/'snapshots.json', snapshots)


if __name__ == '__main__':
    main()
