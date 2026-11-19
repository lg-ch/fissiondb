#!/usr/bin/env python3
"""Verify and aggregate categorical cascade runs; fail on any correctness issue."""
import argparse
import gzip
import hashlib
import json
from pathlib import Path

import numpy as np


def read_rows(path):
    opener = gzip.open if path.suffix == '.gz' else open
    with opener(path, 'rt') as stream:
        return [json.loads(line) for line in stream if line.strip()]


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def summarize(directory, names, truth_path, cases_path, *, require_legacy=False):
    truth_hash = digest(truth_path)
    cases_hash = digest(cases_path)
    with np.load(truth_path, allow_pickle=False) as z:
        query_map = {int(v): i for i, v in enumerate(z['query_ids'])}
        queries = z['query_ids'].copy()
        partitions = z['partitions'].copy()
        filtered = z['ids'].copy()
        unfiltered = z['unfiltered_ids'].copy()
    cases = json.loads(cases_path.read_text())['cases']
    case_map = {c['name']: i for i, c in enumerate(cases)}
    reports, rows, failures = {}, [], []
    if len(query_map) != len(queries):
        failures.append('Truth contains duplicate query IDs')
    if len(set(names)) != len(names):
        failures.append('Run names are duplicated')
    source = None
    metadata = None
    hashes = {}
    for name in names:
        r = json.loads((directory / (name + '.json')).read_text())
        reports[name] = r
        if source is None:
            source = r['source']
        if r['source'] != source or not r['source_unchanged']:
            failures.append(f'{name}: source mismatch')
        if r['truth_sha256'] != truth_hash:
            failures.append(f'{name}: truth hash mismatch')
        if 'cases_sha256' in r and r['cases_sha256'] != cases_hash:
            failures.append(f'{name}: cases hash mismatch')
        if 'fields_sha256' in r and r['fields_sha256'] != digest(cases_path.with_name('fields.json')):
            failures.append(f'{name}: fields hash mismatch')
        if 'metadata_source_unchanged' in r and not r['metadata_source_unchanged']:
            failures.append(f'{name}: metadata changed')
        if 'metadata_source' in r:
            if metadata is None:
                metadata = r['metadata_source']
            if r['metadata_source'] != metadata:
                failures.append(f'{name}: metadata identity mismatch across runs')
        config = r['configuration']
        family = bool(config['legacy'])
        if hashes.setdefault(family, r['library_sha256']) != r['library_sha256']:
            failures.append(f'{name}: library changed within comparison family')
        if r['affinity'] != [r['configuration']['cpu']]:
            failures.append(f'{name}: affinity mismatch')
        for memory in [r['before_open'], r['after_open'], r['after_close']] + [s['resources'] for s in r['results']]:
            events = dict(line.split() for line in memory['memory.events'].splitlines())
            if int(memory['memory.max']) > 1_000_000_000 or memory['memory.swap.max'] != '0':
                failures.append(f'{name}: memory cap violated')
            if int(memory['memory.peak']) > int(memory['memory.max']):
                failures.append(f'{name}: memory peak exceeds cap')
            if int(events['oom']) or int(events['oom_kill']):
                failures.append(f'{name}: OOM')
        path = directory / (name + '.jsonl')
        if not path.exists():
            path = path.with_suffix(path.suffix + '.gz')
        measured = read_rows(path)
        selected = np.flatnonzero(partitions == config['split'])
        if config.get('count'):
            selected = selected[:config['count']]
        expected = {(case, int(queries[qi])) for case in config['cases'] for qi in selected}
        if len(set(config['cases'])) != len(config['cases']) or not expected:
            failures.append(f'{name}: invalid requested panel')
        if any(case != 'unfiltered' and case not in case_map for case in config['cases']):
            failures.append(f'{name}: unknown requested case')
        if family and config['cases'] != ['unfiltered']:
            failures.append(f'{name}: legacy run contains filtered cases')
        if len(measured) != len(expected):
            failures.append(f'{name}: incomplete query panel')
        seen = set()
        for row in measured:
            row = dict(row, run=name)
            key = row['case'], row['query']
            if key in seen:
                failures.append(f'{name}: duplicate query {key}')
            seen.add(key)
            if any(row[k] != config[k] for k in ('probes', 'pool', 'rerank', 'legacy', 'split')):
                failures.append(f'{name}: row/configuration mismatch')
            if row['query'] not in query_map:
                failures.append(f'{name}: unknown query')
                continue
            qi = query_map[row['query']]
            if row['split'] != str(partitions[qi]):
                failures.append(f'{name}: split mismatch')
            if row['case'] != 'unfiltered' and row['case'] not in case_map:
                failures.append(f'{name}: unknown measured case')
                continue
            gt = (unfiltered[qi] if row['case'] == 'unfiltered' else filtered[case_map[row['case']], qi])[:10]
            recall = len(set(row['ids']) & set(map(int, gt))) / 10
            if recall != row['recall'] or len(row['ids']) != 10 or len(set(row['ids'])) != 10:
                failures.append(f'{name}: recall or unique results mismatch')
            if len(row['scores']) != 10 or not np.isfinite(row['scores']).all() or np.any(np.diff(row['scores']) > 0):
                failures.append(f'{name}: invalid scores')
            if not np.isfinite(row['ms']) or row['ms'] <= 0 or not np.isfinite(row['physical_read_bytes']) or row['physical_read_bytes'] < 0:
                failures.append(f'{name}: invalid timing or IO measurement')
            if row['case'] != 'unfiltered':
                if row['categories']['matched_assignments'] != row['stats']['stage1_scored']:
                    failures.append(f'{name}: candidate admission counter mismatch')
                if row['categories']['decoded_assignments'] < row['stats']['stage1_scored']:
                    failures.append(f'{name}: decoded counter mismatch')
            rows.append(row)
        if seen != expected:
            failures.append(f'{name}: requested query/case panel mismatch')
    groups = {}
    for row in rows:
        key = row['case'], row['probes'], row['pool'], row['rerank'], row['legacy'], row['split']
        groups.setdefault(key, []).append(row)
    tables = []
    for key, panel in sorted(groups.items()):
        # Repeated measurements must preserve exact outputs and algorithmic counters.
        first = {}
        for row in panel:
            previous = first.setdefault(row['query'], row)
            if row['ids'] != previous['ids'] or row['scores'] != previous['scores']:
                failures.append(f'{key}: nonrepeatable query {row["query"]}')
            for counter in ('stage1_scored', 'stage1_reads', 'stage1_bytes', 'stage2_scored', 'stage2_bytes', 'rerank_reads'):
                if row['stats'][counter] != previous['stats'][counter]:
                    failures.append(f'{key}: nonrepeatable {counter}')
        run_reports = [reports[n] for n in sorted({r['run'] for r in panel})]
        tables.append(dict(case=key[0], probes=key[1], pool=key[2], rerank=key[3], legacy=key[4], split=key[5],
            measurements=len(panel), distinct_queries=len(first), runs=sorted({r['run'] for r in panel}),
            recall=float(np.mean([r['recall'] for r in panel])),
            p50_ms=float(np.median([r['ms'] for r in panel])),
            p95_ms=float(np.percentile([r['ms'] for r in panel], 95)),
            physical_bytes=float(np.mean([r['physical_read_bytes'] for r in panel])),
            mean_stats={k: float(np.mean([r['stats'][k] for r in panel])) for k in panel[0]['stats']},
            mean_categories={k: float(np.mean([r['categories'][k] for r in panel])) for k in panel[0]['categories']},
            rss_query_end_max=max(s['resources']['rss_bytes'] for r in run_reports for s in r['results'] if s['case'] == key[0]),
            rss_peak_max=max(r['after_close']['maxrss_bytes'] for r in run_reports),
            cgroup_peak_max=max(int(r['after_close']['memory.peak']) for r in run_reports),
            cgroup_query_end_max=max(int(s['resources']['memory.current']) for r in run_reports for s in r['results'] if s['case'] == key[0])))
    legacy = {(r['query'], r['probes'], r['pool'], r['rerank'], r['split']): r for r in rows if r['legacy']}
    comparisons = 0
    control_rows = [r for r in rows if not r['legacy'] and r['case'] == 'unfiltered']
    need_control = require_legacy or bool(legacy)
    if need_control and not control_rows:
        failures.append('No new unfiltered queries for the legacy comparison')
    for row in rows:
        if row['legacy'] or row['case'] != 'unfiltered':
            continue
        old = legacy.get((row['query'], row['probes'], row['pool'], row['rerank'], row['split']))
        if old is None:
            if need_control:
                failures.append(f'Missing matching legacy control for query {row["query"]}')
            continue
        comparisons += 1
        if row['ids'] != old['ids'] or row['scores'] != old['scores']:
            failures.append('Unfiltered results changed versus frozen legacy library')
        for k in ('stage1_scored', 'stage1_reads', 'stage1_bytes', 'stage2_scored', 'stage2_bytes', 'rerank_reads'):
            if row['stats'][k] != old['stats'][k]:
                failures.append(f'Unfiltered counter changed: {k}')
    control_complete = bool(control_rows) and comparisons == len(control_rows)
    return dict(verified=not failures, failures=failures, results=tables,
                legacy_control_status='verified' if control_complete and not failures else 'failed' if need_control else 'not_measured',
                legacy_comparisons=comparisons, searches=len(rows), runs=list(names),
                truth_sha256=truth_hash,
                verification_scope='Exact result/counter repeatability, GT recall and recorded resource limits; latency statistics are measurements, not a performance non-regression guarantee.')


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--study', type=Path, required=True)
    p.add_argument('--names', nargs='+', required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--require-legacy', action='store_true', help='Require a matching frozen-library control for every new unfiltered query')
    a = p.parse_args()
    result = summarize(a.study / 'results', a.names, a.study / 'truth.npz', a.study / 'cases.json', require_legacy=a.require_legacy)
    with a.output.open('x') as f:
        json.dump(result, f, indent=2)
        f.write('\n')
    print(json.dumps(result, indent=2))
    if not result['verified']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
