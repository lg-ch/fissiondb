#!/usr/bin/env python3
"""Freeze calibration choices, then measure validation in forward/reverse order."""
import argparse
import fcntl
import hashlib
import json
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
STUDY = Path('/home/chatelet/fission-cascade-categories-113m-20261119')
LEGACY = Path('/home/chatelet/fission-cascade113m-20261117/cascade256/static_cascade.so')
UNIT = 'fission-cascade-categories-113m-20261119-'


def save(path, value):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(value, indent=2) + '\n')
    tmp.replace(path)


def guard_idle():
    text = subprocess.check_output(['systemctl', '--user', 'list-units', '--state=running',
        '--type=service', '--no-legend', '--plain', 'fission*'], text=True)
    unexpected = [line for line in text.splitlines() if line.strip() and
                  not line.split()[0].startswith(UNIT) and
                  line.split()[0] != 'fissiondb-console.service']
    if unexpected:
        raise RuntimeError('Other Fission jobs are running: ' + '\n'.join(unexpected))
    return text


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--study', type=Path, default=STUDY)
    a = p.parse_args()
    study = a.study
    with (study / 'controller.lock').open('a+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if json.loads((study / 'pilot-progress.json').read_text())['state'] != 'complete':
            raise RuntimeError('Pilot has not completed')
        cases = json.loads((study / 'cases.json').read_text())['cases']
        pilots = [json.loads((study / 'results' / f'pilot-{n}.json').read_text())
                  for n in (1536, 3072, 6144)]
        chosen = {}
        for case in cases:
            for pilot in pilots:
                r = next(r for r in pilot['results'] if r['case'] == case['name'])
                if r['recall'] >= .97:
                    chosen[case['name']] = dict(probes=pilot['configuration']['probes'],
                                              pool=pilot['configuration']['pool'],
                                              calibration_recall=r['recall'])
                    break
            if case['name'] not in chosen:
                raise RuntimeError(f'No pilot reaches 97% for {case["name"]}; investigate before validation')
        lib = study / 'cascade256-categories.so'
        files = [lib, LEGACY, HERE / 'static_cascade.c', HERE / 'static_categories.inc',
                 HERE / 'category_run.py', HERE / 'category_summary.py', Path(__file__).resolve(),
                 study / 'truth.npz', study / 'fields.json', study / 'cases.json']
        frozen = {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in files}
        with (study / 'confirmation-plan.json').open('x') as f:
            json.dump(dict(chosen=chosen, frozen_sha256=frozen, query_split='validation',
                           queries=64, rerank=400, cpu=17, memory_limit=1000000000,
                           initial_services=guard_idle()), f, indent=2)
            f.write('\n')
        names = []

        def run(name, case, probes=1536, pool=4000, legacy=False):
            guard_idle()
            save(study / 'confirmation-progress.json', dict(state='running', step=name, done=len(names)))
            cmd = ['systemd-run', '--user', '--wait', '--pipe', '--collect', '--unit=' + UNIT + name,
                   '-p', 'MemoryMax=1000000000', '-p', 'MemorySwapMax=0', '-p', 'AllowedCPUs=17',
                   '--working-directory=' + str(REPO), '/usr/bin/python3', '-u', str(HERE / 'category_run.py'),
                   'query', '--study', str(study), '--library', str(LEGACY if legacy else lib),
                   '--name', name, '--cpu', '17', '--split', 'validation', '--count', '64',
                   '--probes', str(probes), '--pool', str(pool), '--rerank', '400', '--cases', case]
            if legacy:
                cmd.append('--legacy')
            subprocess.run(cmd, check=True)
            names.append(name)

        try:
            run('final-legacy-a', 'unfiltered', legacy=True)
            run('final-unfiltered-a', 'unfiltered')
            for case in cases:
                c = chosen[case['name']]
                run('final-' + case['name'] + '-a', case['name'], c['probes'], c['pool'])
            for case in reversed(cases):
                c = chosen[case['name']]
                run('final-' + case['name'] + '-b', case['name'], c['probes'], c['pool'])
            run('final-unfiltered-b', 'unfiltered')
            run('final-legacy-b', 'unfiltered', legacy=True)
            for path, expected in frozen.items():
                if hashlib.sha256(Path(path).read_bytes()).hexdigest() != expected:
                    raise RuntimeError('Frozen artifact changed: ' + path)
            subprocess.run(['/usr/bin/python3', str(HERE / 'category_summary.py'), '--study', str(study),
                            '--names', *names, '--require-legacy', '--output', str(study / 'summary.json')], check=True)
            save(study / 'confirmation-progress.json', dict(state='complete_verified', runs=names,
                  final_services=guard_idle(), frozen_hashes_unchanged=True))
        except BaseException as error:
            save(study / 'confirmation-progress.json', dict(state='failed', error=repr(error), completed=names))
            raise


if __name__ == '__main__':
    main()
