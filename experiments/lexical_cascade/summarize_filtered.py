#!/usr/bin/env python3
"""Audit every filtered-hybrid pass and aggregate only declared query panels."""
import argparse
import json
from pathlib import Path

import bench_hybrid as B
from bench_filtered import aggregate
from measure_filtered import CASES, checked_pass, query_ids


def summarize(output):
    output = Path(output)
    controller = json.loads((output/'controller-summary.json').read_text())
    configuration = json.loads((output/'configuration.json').read_text())
    plan = json.loads((output/'plan.json').read_text())
    study = Path(configuration['study'])
    panel = json.loads((study/'panel.json').read_text())
    validation_ids = query_ids(panel, 'validation')
    if not controller['complete'] or not controller['source_unchanged']:
        raise ValueError('Controller did not finish on unchanged inputs')
    hashes = json.loads((output/'final-hashes.json').read_text())
    if any(item['expected'] != item['actual'] for item in hashes.values()):
        raise ValueError('Final source/reference hashes disagree')
    for path, item in hashes.items():
        if Path(path).is_file() and B.digest(path) != item['actual']:
            raise ValueError('Frozen file changed after measurement: '+path)
    groups, repeats, reports, failures = {}, {}, {}, []
    for entry in controller['validation_runs']:
        path = Path(entry['report'])
        if B.digest(path) != entry['report_sha256']:
            raise ValueError('Validation report changed')
        report = json.loads(path.read_text())
        rows = [json.loads(line) for line in path.with_suffix('.jsonl').read_text().splitlines()]
        checked_pass(report, rows, case=entry['case'], split='validation', probes=entry['probes'],
                     regime=entry['regime'], expected_ids=validation_ids)
        if report['affinity'] != [17] or not report['source_unchanged']:
            failures.append(entry['name']+': source/affinity mismatch')
        if report['result'] != aggregate(rows):
            failures.append(entry['name']+': raw observations differ from report aggregate')
        for row in rows:
            state = row['resources']
            events = dict(line.split() for line in state['memory.events'].splitlines())
            if (state['memory.swap.max'] != '0' or int(events['oom']) or int(events['oom_kill'])
                    or not 990_000_000 <= int(state['memory.max']) <= 1_000_000_000):
                failures.append(entry['name']+': memory cap/swap/OOM violation')
            if row['status'] == 'ok':
                if not all(row[key] for key in ('lexical_exact', 'fusion_exact', 'filter_exact')):
                    failures.append(entry['name']+': lexical/fusion/predicate correctness failed')
                key = entry['case'], row['query_id']
                value = {stage: row[stage] for stage in ('lexical', 'dense', 'rrf')}
                previous = repeats.setdefault(key, value)
                if previous != value:
                    failures.append(entry['name']+': IDs/scores changed across repeats/cache regimes')
        groups.setdefault(entry['case']+'/'+entry['regime'], []).extend(rows)
        reports[entry['name']] = report
    expected = {case+'/'+regime for case in CASES if configuration['selections'][case]['validate']
                for regime in ('retained', 'evicted')}
    if set(groups) != expected or any(len(rows) != 128 for rows in groups.values()):
        failures.append('Expected two complete64-query passes in both cache regimes for each validated case')
    activity = json.loads((output/'activity.json').read_text())
    validation = {key: aggregate(rows) for key, rows in groups.items()}
    opening = {name: dict(report['opening'], peak_rss_bytes=report['after_open']['maxrss_bytes'],
                         cgroup_peak_bytes=int(report['after_open']['memory.peak'])) for name, report in reports.items()}
    baseline_relative = {}
    for key, result in validation.items():
        _, regime = key.split('/')
        baseline = validation.get('unfiltered/'+regime)
        if baseline and result['latency_ms']['p50'] and baseline['latency_ms']['p50']:
            baseline_relative[key] = dict(median_ratio=result['latency_ms']['p50']/baseline['latency_ms']['p50'],
                physical_read_ratio=result['physical_read_bytes']['mean']/baseline['physical_read_bytes']['mean'])
    return dict(verified=not failures, failures=failures, all_cases_validated=controller['all_cases_validated'],
        not_validated=controller['not_validated'], configurations=configuration['selections'],
        validation=validation, opening=opening, baseline_relative=baseline_relative,
        source=plan['source'], native_sha256=configuration['native_sha256'], cascade_sha256=configuration['cascade_sha256'],
        queries=64, searches=sum(len(rows) for rows in groups.values()), activity_samples=len(activity),
        all_successful_rankings_identical_across_repeats=not any('IDs/scores' in text for text in failures),
        notes=['Agreement with exact filtered FTS5top100 + exhaustive vector top100 RRF60; not judged relevance.',
               'Metadata are synthetic and independent of document semantics. Panel reused from previous unfiltered study.',
               'Missing or censored cases remain explicit; no result-dependent validation exclusion.'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    result = summarize(args.output)
    B.exclusive(args.output/'summary.json', result)
    print(json.dumps(result, indent=2))
    if not result['verified']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
