#!/usr/bin/env python3
"""Summarize verified QPS campaigns, retaining raw counts and resource limits."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import statistics


def distribution(values):
    values = sorted(values)
    if not values: return None
    def p(q):
        pos = (len(values)-1)*q; lo = int(pos); hi = min(lo+1, len(values)-1)
        return values[lo]+(values[hi]-values[lo])*(pos-lo)
    return dict(count=len(values), p50=p(.5), p95=p(.95), p99=p(.99),
                mean=statistics.mean(values), maximum=values[-1])


def pairs(text):
    return {k: int(v) for k, v in (line.split() for line in text.splitlines())}


def summarize(directory, exclusions=None):
    directory = Path(directory)
    summary = json.loads((directory/'summary.json').read_text())
    if not summary['verified']: raise ValueError('Unverified campaign')
    excluded = {}
    for item in exclusions or []:
        name = item['name']
        if name not in summary['passes'] or name in excluded or not item.get('reason'):
            raise ValueError('Exclusions require an existing unique pass and explicit reason')
        excluded[name] = dict(item, observed_qps=summary['passes'][name]['result']['window_qps'])
    grouped = defaultdict(list)
    for name, report in summary['passes'].items():
        if name in excluded: continue
        c = report['configuration']
        key = (c['mode'], c.get('case','vector113m'), c['sessions'], len(set(c['cpus'])))
        grouped[key].append((name, report))
    result = []
    for key, passes in grouped.items():
        raw = []; resources = []; measured_resources = []; intervals = []
        for name, report in passes:
            if not report['verified'] or not report['result']['verified']:
                raise ValueError('Unverified pass '+name)
            rows = [json.loads(line) for line in (directory/name/'queries.jsonl').read_text().splitlines()]
            if len(rows) != report['result']['requests_completed'] or any(r['status']!='ok' or r.get('validation_error') for r in rows):
                raise ValueError('Incomplete/failed query stream')
            if sum(r['completed_in_window'] for r in rows) != report['result']['successful_completions_in_window']:
                raise ValueError('Window completion count mismatch')
            raw.extend(rows)
            a, b = report['before_measurement'], report['after_measurement']
            interval = dict(seconds=(b['at_ns']-a['at_ns'])/1e9,
                process_cpu_seconds=sum(b['process_cpu_seconds'].values())-sum(a['process_cpu_seconds'].values()),
                cgroup_cpu_seconds=(pairs(b['cpu.stat'])['usage_usec']-pairs(a['cpu.stat'])['usage_usec'])/1e6,
                physical_read_bytes=b['process_io']['read_bytes']-a['process_io']['read_bytes'],
                completed=len(rows))
            intervals.append(interval)
            samples = [json.loads(line) for line in (directory/name/'resources.jsonl').read_text().splitlines()]
            resources.extend([report['before_open'], report['after_open'], a, b, *samples])
            measured_resources.extend([a,b]+[r for r in samples if a['at_ns']<=r['at_ns']<=b['at_ns']])
        for r in resources:
            events = pairs(r['memory.events'])
            if events['oom'] or events['oom_kill'] or int(r['memory.swap.current']):
                raise ValueError('OOM or swap observed')
        unique = {}
        for row in raw:
            qi = str(row.get('query_id',row.get('query')))
            value = row['value']
            fingerprint = (value['ids'],value['scores'],row['recall_at_10'])
            if qi in unique and unique[qi] != fingerprint:
                raise ValueError('Repeated query result changed')
            unique[qi] = fingerprint
        seconds = sum(r['result']['window_seconds'] for _,r in passes)
        completions = sum(r['result']['successful_completions_in_window'] for _,r in passes)
        elapsed = sum(i['seconds'] for i in intervals); calls = len(raw)
        result.append(dict(mode=key[0],case=key[1],sessions=key[2],cpu_cores=key[3],passes=[n for n,_ in passes],
            measured_window_seconds=seconds,window_completions=completions,window_qps=completions/seconds,
            per_pass_qps=[r['result']['window_qps'] for _,r in passes],
            completed_including_drain=calls,distinct_queries=len(unique),
            recall_at_10_unique_queries=statistics.mean(v[2] for v in unique.values()),
            latency={k:distribution(r[k] for r in raw) for k in ('queue_ms','execution_ms','return_ms','end_to_end_ms')},
            mean_process_cpu_cores=sum(i['process_cpu_seconds'] for i in intervals)/elapsed,
            mean_cgroup_cpu_cores=sum(i['cgroup_cpu_seconds'] for i in intervals)/elapsed,
            process_cpu_ms_per_query=1000*sum(i['process_cpu_seconds'] for i in intervals)/calls,
            physical_MB_per_query=sum(i['physical_read_bytes'] for i in intervals)/calls/1e6,
            physical_GB_per_second=sum(i['physical_read_bytes'] for i in intervals)/elapsed/1e9,
            peak_process_rss_bytes=max(r['peak_rss_bytes'] for _,r in passes),
            sampled_query_rss_peak_bytes=max(r['rss_bytes'] for r in measured_resources),
            sampled_query_pss_peak_bytes=max(r['smaps_rollup']['Pss_bytes'] for r in measured_resources),
            total_cgroup_peak_bytes=max(r['peak_cgroup_bytes'] for _,r in passes),
            sampled_query_cgroup_peak_bytes=max(int(r['memory.current']) for r in measured_resources),
            max_limit_hits=sum(pairs(r['after_measurement']['memory.events'])['max'] for _,r in passes),
            oom=0,swap=0,opening_seconds=[r['opening_seconds'] for _,r in passes]))
    return dict(verified=True,source=str(directory),groups=result,
                excluded_passes=list(excluded.values()),original_pass_count=len(summary['passes']),
                caveats=['Closed-loop local completion throughput, not open-loop SLO capacity.',
                         'Latency includes drain requests; QPS excludes completions beyond the window.',
                         'Recall is deduplicated over queries actually observed; coverage is explicit.',
                         'Resource intervals exclude opening/warmup, include query drain and harness.',
                         'Peak RSS/cgroup includes opening; query-only RSS/PSS/cache peaks are sampled.'])


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__); p.add_argument('directory',type=Path)
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--exclusions',type=Path); args = p.parse_args()
    exclusions = json.loads(args.exclusions.read_text())['excluded_passes'] if args.exclusions else None
    with args.output.open('x') as stream:
        json.dump(summarize(args.directory, exclusions),stream,indent=2);stream.write('\n')
