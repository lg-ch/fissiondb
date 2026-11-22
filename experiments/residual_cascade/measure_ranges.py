#!/usr/bin/env python3
"""Calibrate probes on 16 queries, then freeze an ABBA range-filter comparison."""
import argparse
import fcntl
import json
from pathlib import Path
import subprocess

from measure_category_speed import idle_snapshot, monitored_run
from range_study import CASE_NAMES, DEFAULT_PAGES, summarize
from run import save
from static_run import digest

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--library', type=Path, required=True)
    p.add_argument('--probes', type=int, nargs='+', default=[3072, 6144, 12288, 24576])
    p.add_argument('--calibration-target', type=float, default=.98)
    a = p.parse_args()
    if not a.probes or a.probes != sorted(set(a.probes)) or not 1 <= a.probes[0] or a.probes[-1] > 200000:
        p.error('Use increasing positive probe budgets up to 200000')
    if not 0 < a.calibration_target <= 1:
        p.error('Invalid calibration target')
    files = [HERE / n for n in ('static_cascade.c', 'static_ranges.inc', 'static_categories.inc',
        'static_cascade_pages.inc', 'static_category_decode.inc', 'static_prefix_pages.inc',
        'range_api.py', 'range_study.py', 'measure_ranges.py', 'measure_category_speed.py',
        'category_run.py', 'category_truth.py', 'run.py', 'static_run.py')]
    files += [a.library, DEFAULT_PAGES] + [a.output / n for n in ('fields.json', 'cases.json', 'truth.json', 'truth.npz', 'columns/build.json')]
    with (a.output / 'controller.lock').open('a+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        frozen = {str(path): digest(path) for path in files}
        with (a.output / 'measurement-plan.json').open('x') as f:
            json.dump(dict(probe_budgets=a.probes, target=a.calibration_target, cases=CASE_NAMES,
                calibration_queries=16, validation_queries=64, cpu=17, pool=4000, rerank=400,
                memory_max=1000000000, swap_max=0, frozen_sha256=frozen,
                initial_state=idle_snapshot(), note='Historical queries; new filtered GT, no new corpus.'), f, indent=2)
        snapshots, samples, completed, validation, choices = [], [], [], [], {}

        def run(name, case, probes, mode, split, count):
            snapshots.append(dict(name=name, **idle_snapshot()))
            save(a.output / 'measurement-progress.json', dict(state='running', name=name, done=len(completed)))
            command = ['systemd-run', '--user', '--wait', '--pipe', '--collect',
                '--unit=fission-range-' + name, '-p', 'MemoryMax=1000000000', '-p', 'MemorySwapMax=0',
                '-p', 'AllowedCPUs=17', '--working-directory=' + str(REPO), '/usr/bin/python3', '-u',
                str(HERE / 'range_study.py'), 'run', '--output', str(a.output), '--library', str(a.library),
                '--name', name, '--case', case, '--probes', str(probes), '--mode', mode,
                '--split', split, '--count', str(count), '--cpu', '17', '--pool', '4000', '--rerank', '400']
            monitored_run(command, name, samples)
            snapshots.append(dict(name=name+'-after', **idle_snapshot()))
            completed.append(name)
            return json.loads((a.output / (name + '.json')).read_text())

        try:
            for case in CASE_NAMES:
                trials = []
                for probes in a.probes:
                    name = f'pilot-{case}-{probes}'
                    report = run(name, case, probes, 'paged', 'calibration', 16)
                    result = report['results']
                    trial = dict(name=name, probes=probes, recall=result['recall'], p50_ms=result['p50_ms'])
                    trials.append(trial)
                    if trial['recall'] >= a.calibration_target:
                        break
                chosen = next((t for t in trials if t['recall'] >= a.calibration_target),
                              max(trials, key=lambda t: (t['recall'], -t['probes'])))
                choices[case] = dict(chosen=chosen, trials=trials, reached_target=chosen['recall'] >= a.calibration_target)
            with (a.output / 'choices-before-validation.json').open('x') as f:
                json.dump(choices, f, indent=2)
            for case in CASE_NAMES:
                for repeat, mode in enumerate(('dense', 'paged', 'paged', 'dense')):
                    name = f'validation-{case}-{repeat}-{mode}'
                    run(name, case, choices[case]['chosen']['probes'], mode, 'validation', 64)
                    validation.append(name)
            for path, expected in frozen.items():
                if digest(Path(path)) != expected:
                    raise RuntimeError('Frozen source changed: ' + path)
            result = summarize(a.output, validation)
            with (a.output / 'summary.json').open('x') as f:
                json.dump(result, f, indent=2)
            if not result['verified']:
                raise RuntimeError(result['failures'])
            save(a.output / 'measurement-progress.json', dict(state='complete_verified', runs=validation, choices=choices))
        except BaseException as error:
            save(a.output / 'measurement-progress.json', dict(state='failed', error=str(error), completed=completed))
            raise
        finally:
            save(a.output / 'measurement-snapshots.json', snapshots)
            save(a.output / 'measurement-activity.json', samples)


if __name__ == '__main__':
    main()
