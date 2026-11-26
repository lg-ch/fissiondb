#!/usr/bin/env python3
"""Read pidstat/service evidence; never launches or changes a benchmark.

Usage: python3 analyze_host_activity.py CAMPAIGN --output NEW_REPORT.json
CPU column in pidstat is the last observed CPU, not an affinity or per-core
usage measurement. Sparse samples cannot establish causality.
"""
import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import re


def read_pidstat(path):
    cpu, io = [], []
    mode = None
    for number, line in enumerate(path.read_text().splitlines(), 1):
        values = line.split()
        if 'UID' in values and 'PID' in values:
            mode = 'cpu' if '%CPU' in values else 'io' if 'kB_rd/s' in values else None
            continue
        if not mode or not values or not re.fullmatch(r'\d\d:\d\d:\d\d', values[0]):
            continue
        try:
            if mode == 'cpu':
                row = dict(time=values[0], uid=int(values[1]), pid=int(values[2]),
                           cpu_percent=float(values[7]), wait_percent=float(values[6]),
                           last_cpu=int(values[8]), command=' '.join(values[9:]), line=number)
                cpu.append(row)
            else:
                row = dict(time=values[0], uid=int(values[1]), pid=int(values[2]),
                           read_kB_s=float(values[3]), write_kB_s=float(values[4]),
                           cancelled_write_kB_s=float(values[5]), iodelay=int(values[6]),
                           command=' '.join(values[7:]), line=number)
                io.append(row)
        except (ValueError, IndexError) as error:
            raise ValueError(f'Unexpected pidstat row at {path}:{number}') from error
    if not cpu:
        raise ValueError('No CPU samples found')
    # The release campaigns take minutes; midnight requires an explicit date
    # rollover parser instead of silently applying lexicographic windows.
    if any(a['time'] > b['time'] for a, b in zip(cpu, cpu[1:])):
        raise ValueError('Non-monotonic sample time; handle date rollover first')
    return cpu, io


def process_summary(cpu, io, times, exclude, search_cpus):
    groups = defaultdict(lambda: dict(cpu=[], io=[]))
    for kind, rows in (('cpu', cpu), ('io', io)):
        for row in rows:
            if row['time'] in times and row['pid'] not in exclude:
                groups[(row['pid'], row['command'])][kind].append(row)
    result = []
    for (pid, command), rows in groups.items():
        c, d = rows['cpu'], rows['io']
        result.append(dict(pid=pid, command=command,
            cpu_mean_percent_over_window=sum(r['cpu_percent'] for r in c)/len(times),
            cpu_max_percent=max((r['cpu_percent'] for r in c), default=0),
            active_cpu_samples=len(c),
            last_cpu_matches_search_samples=sum(r['last_cpu'] in search_cpus for r in c),
            last_cpus=sorted({r['last_cpu'] for r in c}),
            read_mean_kB_s=sum(r['read_kB_s'] for r in d)/len(times),
            read_max_kB_s=max((r['read_kB_s'] for r in d), default=0),
            write_mean_kB_s=sum(r['write_kB_s'] for r in d)/len(times),
            write_max_kB_s=max((r['write_kB_s'] for r in d), default=0),
            sample_lines=[r['line'] for r in (c+d)]))
    return sorted(result, key=lambda r: (-r['cpu_mean_percent_over_window'], r['pid']))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('campaign', type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--build-stage', default='unspecified',
                        help='Label this evidence, e.g. pre-specialization or specialized')
    args = parser.parse_args()
    root = args.campaign.resolve()
    path = root/'host-activity.log'
    cpu, io = read_pidstat(path)
    reports = {p.parent.name: json.loads(p.read_text()) for p in root.glob('*/report.json')}
    if not reports:
        raise ValueError('No completed pass reports')
    pids = {int(pid) for r in reports.values() for pid in r['cgroup_initial']['processes']}
    passes = {}
    for name, report in reports.items():
        own = set(report['cgroup_initial']['processes'])
        if len(own) != 1 or own != set(report['cgroup_final']['processes']):
            raise ValueError('Expected stable single-process cgroup')
        times = {r['time'] for r in cpu+io if r['pid'] in own}
        if not times:
            raise ValueError('No activity evidence for pass '+name)
        begin, end = min(times), max(times)
        window = {r['time'] for r in cpu if begin <= r['time'] <= end}
        background = process_summary(cpu, io, window, pids, set(report['cpu_affinity']))
        totals = []
        for tick in sorted(window):
            totals.append(dict(time=tick,
                cpu_percent=sum(r['cpu_percent'] for r in cpu if r['time']==tick and r['pid'] not in pids),
                read_kB_s=sum(r['read_kB_s'] for r in io if r['time']==tick and r['pid'] not in pids),
                write_kB_s=sum(r['write_kB_s'] for r in io if r['time']==tick and r['pid'] not in pids)))
        service_path = root/(name+'-service.log')
        service = service_path.read_text()
        passes[name] = dict(pid=next(iter(own)), first_sample=begin, last_sample=end,
            sampled_seconds=len(window), search_cpu_affinity=report['cpu_affinity'],
            service_log=str(service_path), service_succeeded='Finished with result: success' in service,
            cgroup_exclusive_at_boundaries=True, cgroup_peak_bytes=report['cgroup_peak_bytes'],
            memory_events=report['memory_event_deltas'],
            library_sha256=report['library_sha256'],
            background_cpu_mean_percent=sum(r['cpu_percent'] for r in totals)/len(totals),
            background_cpu_max_percent=max(r['cpu_percent'] for r in totals),
            background_read_mean_kB_s=sum(r['read_kB_s'] for r in totals)/len(totals),
            background_read_max_kB_s=max(r['read_kB_s'] for r in totals),
            background_write_mean_kB_s=sum(r['write_kB_s'] for r in totals)/len(totals),
            background_write_max_kB_s=max(r['write_kB_s'] for r in totals),
            background_processes=background,
            largest_background_read_intervals=sorted(totals,key=lambda r:-r['read_kB_s'])[:5],
            largest_background_write_intervals=sorted(totals,key=lambda r:-r['write_kB_s'])[:5])
    result = dict(format='fissiondb-host-activity-audit-v1', campaign=str(root),
        build_stage=args.build_stage,
        host_activity_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        benchmark_pids=sorted(pids),
        comparison=json.loads((root/'comparison.json').read_text()) if (root/'comparison.json').exists() else None,
        service_inventory={name:(root/name).read_text() for name in ('services-before.txt','services-after.txt')},
        passes=passes,
        interpretation=[
            'Descriptive observed activity only: no claim that a background process caused any regression.',
            'Per-process %CPU sums all its threads and cores; CPU column is last observed CPU, not time on the search core.',
            'Sample windows are inferred from benchmark PID activity, include startup/search, and may share boundary intervals.',
            'Absent rows contribute zero to sampled window means; short bursts and unreported processes may be missed.',
            'IO rates use pidstat kB/s units; no device IDs or per-device latency/queue depth were captured.',
            'Non-benchmark PIDs include monitoring/kernel workers, some of which may serve benchmark async IO.',
            'Service snapshots cover running fission* user services only, not all host or container workloads.',
            'Service summary Memory peak disagrees with in-process cgroup readings; use report.json cgroup peak for benchmark memory.',
            'Artifact qualification must be matched by library/build hash; this activity report does not qualify later code changes.'
        ])
    with args.output.open('x') as target:
        json.dump(result,target,indent=2);target.write('\n')
    print(json.dumps({name:{key:row[key] for key in ('pid','first_sample','last_sample',
        'background_cpu_mean_percent','background_cpu_max_percent','background_read_mean_kB_s',
        'background_read_max_kB_s','background_write_mean_kB_s','background_write_max_kB_s')}
        for name,row in passes.items()},indent=2))


if __name__ == '__main__':
    main()
