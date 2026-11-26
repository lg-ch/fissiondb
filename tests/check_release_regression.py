"""Opt-in ABBA performance gate; consumes four real 113M benchmark passes.

Not a pytest microbenchmark: run after bench_release_regression.py, on an idle
host with one fixed CPU. IO variation does not excuse a CPU/scoring regression.
"""
import argparse
import json
import math
from pathlib import Path
import statistics

TIMINGS = ('total_ms', 'route_ms', 'read_ms', 'score_ms', 'rerank_ms')
WORK_COUNTERS = ('stage1_reads', 'stage1_bytes', 'stage1_scored', 'stage2_reads',
                 'stage2_bytes', 'stage2_scored', 'rerank_reads', 'rerank_bytes')


def finite_number(value, name, *, minimum=0, positive=False):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError('Non-finite or non-numeric metric: '+name)
    if value < minimum or (positive and value <= 0):
        raise ValueError('Out-of-range metric: '+name)
    return value


def nonnegative_integer(value, name):
    if type(value) is not int or value < 0:
        raise ValueError('Invalid nonnegative counter: '+name)
    return value


def read_pass(directory):
    report = json.loads((directory/'report.json').read_text())
    rows = [json.loads(line) for line in (directory/'queries.jsonl').open()]
    if report['matching_ids_scores_and_work_counts'] is not True or len(rows) != 600:
        raise ValueError('Incomplete or incorrect regression pass: '+str(directory))
    if [row['query'] for row in rows] != report['query_order']:
        raise ValueError('Query order differs from report')
    if any(type(q) is not int for q in report['query_order']) or set(report['query_order']) != set(range(600, 1200)):
        raise ValueError('Expected exactly the 600 historical validation queries')
    for row in rows:
        finite_number(row['ms'], 'elapsed ms', positive=True)
        if finite_number(row['recall'], 'recall') > 1:
            raise ValueError('Recall is greater than one')
        for name in TIMINGS:
            finite_number(row['stats'][name], name)
        for name in WORK_COUNTERS:
            nonnegative_integer(row['stats'][name], name)
        nonnegative_integer(row['stats']['owned_bytes'], 'owned_bytes')
        if (len(row['ids']) != 10 or len(set(row['ids'])) != 10 or len(row['scores']) != 10 or
                any(type(doc) is not int or not 0 <= doc < 113520750 for doc in row['ids'])):
            raise ValueError('Invalid top-10 result')
        for score in row['scores']:
            finite_number(score, 'result score', minimum=-math.inf)
    for name in ('rss_peak_bytes', 'cgroup_peak_bytes'):
        nonnegative_integer(report[name], name)
    for name, value in report['memory_events'].items():
        nonnegative_integer(value, 'memory event '+name)
    start = nonnegative_integer(report['cgroup_initial']['cpu_stat']['usage_usec'], 'initial CPU use')
    end = nonnegative_integer(report['cgroup_final']['cpu_stat']['usage_usec'], 'final CPU use')
    if end <= start:
        raise ValueError('CPU use did not increase during the benchmark')
    return report, rows


def compare(directory, compute_ratio=1.10, latency_ratio=1.20):
    finite_number(compute_ratio, 'compute threshold', positive=True)
    finite_number(latency_ratio, 'latency threshold', positive=True)
    passes = {name: read_pass(directory/name) for name in ('old-a','new-a','new-b','old-b')}
    reference, reference_rows = passes['old-a']
    for report, rows in passes.values():
        for field in ('input_identities','query_order','historical_inputs','cpu_affinity'):
            if report[field] != reference[field]:
                raise ValueError('ABBA protocol differs: '+field)
        if any((row['ids'], row['scores']) != (old['ids'], old['scores'])
               for row, old in zip(rows, reference_rows)):
            raise ValueError('ABBA IDs or scores differ')
        if any(row['stats'][key] != old['stats'][key]
               for row, old in zip(rows, reference_rows) for key in WORK_COUNTERS):
            raise ValueError('ABBA IO/candidate work counts differ')
        if any(report['memory_events'].get(key) for key in ('max', 'oom', 'oom_kill', 'oom_group_kill')):
            raise ValueError('Memory limit affected the pass')
    groups = {}
    for label in ('old','new'):
        chosen = [passes[label+'-a'], passes[label+'-b']]
        rows = [row for _, items in chosen for row in items]
        elapsed = sorted(row['ms'] for row in rows)
        # Nearest-rank percentile, explicitly independent of NumPy versions.
        groups[label] = dict(queries=len(rows), median_ms=statistics.median(elapsed),
            p95_ms=elapsed[(95*len(elapsed)+99)//100-1],
            score_mean_ms=statistics.mean(row['stats']['score_ms'] for row in rows),
            cpu_ms_per_query=sum(report['cgroup_final']['cpu_stat']['usage_usec']-
                report['cgroup_initial']['cpu_stat']['usage_usec'] for report,_ in chosen)/1000/len(rows),
            recall=statistics.mean(row['recall'] for row in rows),
            rss_peak_bytes=max(report['rss_peak_bytes'] for report,_ in chosen),
            cgroup_peak_bytes=max(report['cgroup_peak_bytes'] for report,_ in chosen))
        for key in ('median_ms','p95_ms','score_mean_ms','cpu_ms_per_query'):
            finite_number(groups[label][key], label+' '+key, positive=True)
    ratios = {key: groups['new'][key]/groups['old'][key]
              for key in ('median_ms','p95_ms','score_mean_ms','cpu_ms_per_query')}
    for key, value in ratios.items():
        finite_number(value, key+' ratio', positive=True)
    failures = [key for key,value in ratios.items()
                if value > (compute_ratio if key in ('score_mean_ms','cpu_ms_per_query') else latency_ratio)]
    return dict(passed=not failures, failures=failures, groups=groups, ratios=ratios,
                thresholds=dict(compute_ratio=compute_ratio, latency_ratio=latency_ratio),
                note='Fixed 113M protocol; CPU includes opening/harness, latency excludes opening. '
                     'Thresholds are regression tolerances, not universal hardware guarantees.')


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory',type=Path)
    parser.add_argument('--output',type=Path)
    args=parser.parse_args()
    result=compare(args.directory)
    encoded=json.dumps(result,indent=2,allow_nan=False)+'\n'
    if args.output:
        with args.output.open('x') as stream: stream.write(encoded)
    print(encoded,end='')
    raise SystemExit(0 if result['passed'] else 1)
