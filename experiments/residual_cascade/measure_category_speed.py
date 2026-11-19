#!/usr/bin/env python3
"""Freeze and repeat lossless categorical optimizations on the existing 113M study."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import subprocess
import time

from category_speed import summarize
from run import save
from static_run import digest

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
CASES = [('unfiltered', 1536), ('eq-2', 3072), ('eq-100', 3072),
         ('eq-10000', 1536), ('in-100-2', 3072), ('and-2-100', 3072)]


def idle_snapshot():
    services = subprocess.check_output(['systemctl', '--user', 'list-units',
        '--state=running', '--type=service', '--no-legend', '--plain', 'fission*'], text=True)
    other = [s for s in services.splitlines() if s.strip() and
             s.split()[0] != 'fissiondb-console.service']
    if other:
        raise RuntimeError('Another Fission service is running: ' + '\n'.join(other))
    processes = subprocess.check_output(['ps', '-eo', 'pid,pcpu,comm', '--sort=-pcpu'], text=True)
    return dict(services=services, processes=processes)


def activity():
    """Read-only interval counters, including processes outside our services."""
    result = {}
    for directory in Path('/proc').iterdir():
        if not directory.name.isdecimal():
            continue
        try:
            stat = (directory / 'stat').read_text()
            fields = stat[stat.rfind(')') + 2:].split()
            io = dict(line.split(': ') for line in (directory / 'io').read_text().splitlines())
            result[directory.name] = dict(name=stat[stat.find('(')+1:stat.rfind(')')],
                ticks=int(fields[11])+int(fields[12]), read=int(io['read_bytes']), write=int(io['write_bytes']))
        except (OSError, ValueError, KeyError, IndexError):
            continue
    return result


def monitored_run(command, name, samples):
    previous, last = activity(), time.monotonic()
    process = subprocess.Popen(command)
    while True:
        try:
            code = process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            code = None
        now, current = time.monotonic(), activity()
        changes = []
        for pid, item in current.items():
            if pid not in previous:
                continue
            old = previous[pid]
            cpu = max(0, item['ticks']-old['ticks']) / os.sysconf('SC_CLK_TCK') / (now-last)
            read, write = max(0, item['read']-old['read']), max(0, item['write']-old['write'])
            if cpu > .02 or read > 1000000 or write > 1000000:
                changes.append(dict(pid=pid, name=item['name'], cpu_cores=cpu, read_bytes=read, write_bytes=write))
        samples.append(dict(run=name, monotonic=now, interval=now-last, activity=changes,
            nvme_temperature=(Path('/sys/class/hwmon/hwmon1/temp1_input').read_text().strip()
                              if Path('/sys/class/hwmon/hwmon1/temp1_input').exists() else None),
            pressure_io=Path('/proc/pressure/io').read_text()))
        previous, last = current, now
        if code is not None:
            if code:
                raise subprocess.CalledProcessError(code, command)
            return


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--source-study', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--library', type=Path, required=True)
    p.add_argument('--prefix-pages', type=Path, required=True)
    p.add_argument('--phase', choices=['pilot', 'validation'], required=True)
    a = p.parse_args()
    a.output.mkdir(parents=True, exist_ok=True)
    with (a.output / 'controller.lock').open('a+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        baseline = a.source_study / 'cascade256-categories.so'
        sources = list(HERE.glob('static_*.inc')) + [HERE / n for n in
            ('static_cascade.c', 'category_speed.py', 'measure_category_speed.py',
             'category_run.py', 'run.py', 'static_run.py')]
        sources += [a.library, baseline, a.prefix_pages] + [a.source_study / n for n in
                    ('truth.npz', 'truth.json', 'cases.json', 'fields.json')]
        frozen = {str(path): digest(path) for path in sources}
        split, count = ('calibration', 16) if a.phase == 'pilot' else ('validation', 64)
        schedule = []
        for case, probes in CASES:
            variants = ['baseline', 'dense'] if case == 'unfiltered' else ['baseline', 'dense', 'paged']
            if a.phase == 'validation':
                variants += variants[::-1]
            for repeat, variant in enumerate(variants):
                schedule.append(dict(name=f'{a.phase}-{case}-{repeat}-{variant}',
                                     case=case, probes=probes, variant=variant))
        with (a.output / f'{a.phase}-plan.json').open('x') as f:
            json.dump(dict(schedule=schedule, frozen_sha256=frozen, split=split, count=count,
                           memory_max=1000000000, swap_max=0, cpu=17, pool=4000, rerank=400,
                           note='Same historical panel and GT; speed comparison, no new holdout.',
                           initial_state=idle_snapshot()), f, indent=2)
        names, snapshots, samples = [], [], []
        try:
            for entry in schedule:
                snapshots.append(dict(name=entry['name'], **idle_snapshot()))
                save(a.output / f'{a.phase}-progress.json', dict(state='running', done=len(names), **entry))
                command = ['systemd-run', '--user', '--wait', '--pipe', '--collect',
                    '--unit=fission-category-speed-' + entry['name'], '-p', 'MemoryMax=1000000000',
                    '-p', 'MemorySwapMax=0', '-p', 'AllowedCPUs=17', '--working-directory=' + str(REPO),
                    '/usr/bin/python3', '-u', str(HERE / 'category_speed.py'), 'run',
                    '--source-study', str(a.source_study), '--output', str(a.output),
                    '--library', str(baseline if entry['variant'] == 'baseline' else a.library),
                    '--name', entry['name'], '--variant', entry['variant'], '--case', entry['case'],
                    '--probes', str(entry['probes']), '--pool', '4000', '--rerank', '400', '--cpu', '17',
                    '--split', split, '--count', str(count)]
                if entry['variant'] == 'paged':
                    command += ['--prefix-pages', str(a.prefix_pages)]
                monitored_run(command, entry['name'], samples)
                snapshots.append(dict(name=entry['name'] + '-after', **idle_snapshot()))
                names.append(entry['name'])
            for path, expected in frozen.items():
                if digest(Path(path)) != expected:
                    raise RuntimeError('Frozen input changed: ' + path)
            result = summarize(a.output, names, a.source_study)
            with (a.output / f'{a.phase}-summary.json').open('x') as f:
                json.dump(result, f, indent=2)
            if not result['verified']:
                raise RuntimeError(result['failures'])
            save(a.output / f'{a.phase}-progress.json', dict(state='complete_verified', runs=names))
        except BaseException as error:
            save(a.output / f'{a.phase}-progress.json', dict(state='failed', completed=names, error=str(error)))
            raise
        finally:
            save(a.output / f'{a.phase}-snapshots.json', snapshots)
            save(a.output / f'{a.phase}-activity.json', samples)


if __name__ == '__main__':
    main()
