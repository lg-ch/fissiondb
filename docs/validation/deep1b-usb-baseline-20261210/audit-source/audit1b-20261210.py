#!/usr/bin/env python3
"""Independent, read-only result audit after the sealed 1B worker has exited."""
import hashlib
import json
import math
import os
from pathlib import Path
import statistics
import subprocess
import time

import numpy as np

W = Path(__file__).resolve().parent
PROOF = W / 'full1b-evaluation-a1'
OUT = W / 'full1b-measure-20261210-a1'
UNIT = 'fission-deep1b-measure1b-20261210-a1.service'


def sha(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for data in iter(lambda: f.read(1024 * 1024), b''):
            h.update(data)
    return h.hexdigest()


def read(path):
    return json.loads(Path(path).read_text())


def lines(path):
    return [json.loads(row) for row in Path(path).read_text().splitlines() if row]


def require(value, message):
    if not value:
        raise ValueError(message)


def histogram(values):
    values = sorted(values)
    return dict(count=len(values), median=statistics.median(values),
                p95=values[math.ceil(.95 * len(values)) - 1], maximum=values[-1])


def same_float(a, b):
    return math.isclose(a, b, rel_tol=1e-14, abs_tol=1e-14)


def main():
    props = ('ActiveState', 'SubState', 'MainPID', 'InvocationID', 'Result', 'ExecMainStatus')
    command = ['systemctl', '--user', 'show', UNIT]
    for prop in props:
        command.extend(['-p', prop])
    unit = dict(row.split('=', 1) for row in subprocess.check_output(command, text=True).splitlines())
    require(unit['MainPID'] == '0', 'Worker is not closed')
    require(unit['InvocationID'] == '2060f969bdeb454ea532c4b5dfa7c1fe', 'Unexpected measured invocation')
    original_report, protocol, cases = read(OUT / 'report.json'), read(PROOF / 'protocol.json'), read(PROOF / 'cases.json')
    recovery = original_report['status'] == 'failed'
    report = original_report
    header_diagnostic = None
    if recovery:
        require(unit['Result'] == 'exit-code' and unit['ExecMainStatus'] == '1' and unit['SubState'] == 'failed', 'Unexpected failure status')
        header_diagnostic = read(W / 'full1b-launch-20261210-a1/live-header-binding-diagnostic.json')
        require(len(header_diagnostic['mismatches']) == 1 and header_diagnostic['reconstructed_before_matches_bound_sha'] and
                header_diagnostic['reserved_matches_base_tag_header_hash'] and all(i['identical'] for i in header_diagnostic['large_identities']),
                'Not the diagnosed unique header binding change')
        changed_path = header_diagnostic['mismatches'][0]['path']
        expected_error = 'ValueError(' + repr('Bound artifact changed: ' + changed_path) + ')'
        require(original_report['error'] == original_report['terminal_error'] == expected_error and
                original_report['validation_measurements'] == 128, 'Failure is not exclusively terminal live-header binding')
        current = Path(changed_path).read_bytes()
        before = (W / 'full1b-launch-20261210-a1/reconstructed-pre-open-live.log').read_bytes()
        require(len(current) == len(before) == 64 and current[:56] == before[:56] and before[56:] == b'\0' * 8,
                'Journal contains other changes or live records')
        with (Path(changed_path).parent / 'base-tags.bin').open('rb') as stream:
            tag_header = stream.read(80)
        require(current[56:] == tag_header[72:80], 'Journal binding differs from metadata header hash')
        require(sha(changed_path) == header_diagnostic['mismatches'][0]['after'] and
                hashlib.sha256(before).hexdigest() == header_diagnostic['mismatches'][0]['before'], 'Header proof SHA mismatch')
        raw = lines(OUT / 'queries.jsonl')
        frozen = read(OUT / 'frozen.json')
        report = dict(status='complete', count=1_000_000_000, dimensions=96,
                      chosen=frozen['chosen'], calibrations=original_report['calibrations'],
                      validation_queries=64, validation_measurements=len(raw),
                      recall=statistics.mean(r['recall'] for r in raw), served_ms=histogram([r['served_ms'] for r in raw]),
                      passes=[dict(repeat=i, recall=statistics.mean(r['recall'] for r in raw if r['repeat'] == i),
                                   served_ms=histogram([r['served_ms'] for r in raw if r['repeat'] == i])) for i in range(2)],
                      memory=original_report['memory'], memory_includes_open_audit_and_close=True,
                      affinity=read(OUT / 'measurement-contract.json')['affinity'])
        report['validation_target_met'] = report['recall'] >= .98
        report['served_p95_target_met'] = report['served_ms']['p95'] <= 400
    else:
        require(unit['Result'] == 'success' and unit['ExecMainStatus'] == '0' and unit['SubState'] == 'exited', 'Unexpected success status')
    require(report['status'] in ('complete', 'calibration_target_failed'), 'Worker technical failure')
    require(report['count'] == 1_000_000_000 and report['dimensions'] == 96, 'Report corpus shape differs')
    contract = read(OUT / 'measurement-contract.json')
    require(contract['protocol_sha256'] == sha(PROOF / 'protocol.json'), 'Protocol SHA mismatch')
    require(contract['binding_sha256'] == sha(PROOF / 'binding.json'), 'Binding SHA mismatch')
    require(contract['script_sha256'] == sha(W / 'evaluate1b.py'), 'Evaluator changed')
    require(contract['native_library_sha256'] == sha(protocol['native_library']['path']), 'Library changed')
    require(contract['native_library_sha256'] == protocol['native_library']['sha256'], 'Library differs from protocol')
    binding = read(PROOF / 'binding.json')
    actual_small = {p: sha(p) for p in binding['small_sha256']}
    mismatches = [p for p in actual_small if actual_small[p] != binding['small_sha256'][p]]
    require(mismatches == ([header_diagnostic['mismatches'][0]['path']] if recovery else []), 'Unexpected bound artifact changed')
    for path, expected in binding['large_identities'].items():
        stat = Path(path).stat()
        current = dict(device=stat.st_dev, inode=stat.st_ino, size=stat.st_size,
                       mtime_ns=stat.st_mtime_ns, ctime_ns=stat.st_ctime_ns)
        require(all(current[k] == expected[k] for k in current), 'Large payload identity changed: ' + path)
    sources = {path: sha(path) for path in protocol['source_sha256']}
    require(sources == protocol['source_sha256'], 'Sealed Python sources changed')
    require(len(cases) == 128 and len({c['query_id'] for c in cases}) == 128, 'Panel is not 128 unique queries')
    require(not set(c['query_id'] for c in cases) & set(protocol['panel']['excluded_query_ids']), 'Pilot queries reused')
    require([c['split'] for c in cases] == ['calibration'] * 64 + ['validation'] * 64, 'Panel split mismatch')
    require([c['query_id'] for c in cases] == protocol['panel']['query_ids'], 'Panel query IDs differ from protocol')
    case_sha = hashlib.sha256(json.dumps(cases, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()
    require(case_sha == protocol['panel']['cases_sha256'], 'Panel predicates differ from protocol')
    with np.load(PROOF / 'truth.npz', allow_pickle=False) as t:
        truth, eligible = t['ids'].copy(), t['eligible'].copy()
    require(truth.shape == (128, 10) and eligible.shape == (128,), 'Exact oracle shapes differ')
    oracle = read(PROOF / 'oracle-filtered/oracle.json')
    require(oracle['status'] == 'complete' and oracle['artifact_sha256'] == sha(PROOF / 'truth.npz'), 'Oracle receipt mismatch')
    require(oracle['documents'] == 1_000_000_000 and oracle['queries'] == 128 and oracle['top_k'] == 10, 'Oracle coverage differs')
    require(sha(PROOF / 'truth.npz') == sha(PROOF / 'oracle-filtered/truth.npz'), 'Oracle copy mismatch')
    positions = {c['query_id']: i for i, c in enumerate(cases)}

    def audit_row(row, probes):
        pos = positions[row['query_id']]
        case = cases[pos]
        ids, scores, stats = row['ids'], row['scores'], row['stats']
        require(len(ids) == len(set(ids)) == len(scores) == 10, 'Invalid top10')
        require(all(0 <= i < 1_000_000_000 for i in ids), 'ID outside true corpus')
        require(all(math.isfinite(s) for s in scores) and scores == sorted(scores, reverse=True), 'Invalid scores')
        for doc in ids:
            category = ((doc * 2654435761) >> 31) & 1
            date = 1704067200_000_000 + ((((doc * 11400714819323198485) & ((1 << 64) - 1)) >> 32) % 365) * 86400_000_000
            require(category == case['category'] and doc % 11 != 0 and case['lower'] <= date < case['upper'], 'Predicate mismatch')
        recall = len(set(ids) & set(map(int, truth[pos]))) / 10
        require(same_float(recall, row['recall']), 'Raw recall mismatch')
        require(stats['snapshot']['count'] == 1_000_000_000 and stats['snapshot']['deleted_count'] == 0 and
                stats['snapshot']['filter_cardinality'] == int(eligible[pos]), 'Exact snapshot/cardinality mismatch')
        require(stats['probes'] == probes and not stats['budget_limited'] and not stats['deadline_exceeded'], 'Probe budget mismatch')
        require(type(stats['entries']) is int and stats['entries'] >= 10, 'Invalid candidate count')
        require(math.isfinite(row['served_ms']) and row['served_ms'] >= 0, 'Invalid served latency')
        return recall

    calibration = lines(OUT / 'calibration.jsonl')
    require(len(calibration) == 64 * len(report['calibrations']), 'Calibration row count mismatch')
    recomputed = []
    for n, result in enumerate(report['calibrations']):
        rows = calibration[n * 64:(n + 1) * 64]
        require(result['nprobe'] == protocol['search']['probes'][n], 'Calibration grid order changed')
        require(result['rerank'] == protocol['search']['rerank'] == 400, 'Calibration rerank differs')
        require([r['query_id'] for r in rows] == [c['query_id'] for c in cases[:64]], 'Calibration order differs')
        require(all(r['nprobe'] == result['nprobe'] for r in rows), 'Mixed calibration budget')
        recall = statistics.mean(audit_row(r, result['nprobe']) for r in rows)
        require(same_float(recall, result['recall']), 'Calibration mean differs')
        require(histogram([r['served_ms'] for r in rows]) == result['latency_ms'], 'Calibration timing aggregate differs')
        recomputed.append(dict(nprobe=result['nprobe'], recall=recall, latency_ms=result['latency_ms']))
    rows = []
    if report['status'] == 'complete':
        frozen = read(OUT / 'frozen.json')
        require(frozen['validation_seen'] is False and frozen['chosen'] == report['chosen'], 'Frozen budget differs')
        require(frozen['protocol_sha256'] == contract['protocol_sha256'], 'Frozen protocol SHA differs')
        require(frozen['calibrations'] == report['calibrations'], 'Frozen calibration history differs')
        require(report['chosen'] == report['calibrations'][-1], 'Selected budget is not final calibration')
        require(all(c['recall'] < .99 for c in report['calibrations'][:-1]) and report['chosen']['recall'] >= .99,
                'Not first successful calibration budget')
        require((OUT / 'frozen.json').stat().st_mtime_ns <= (OUT / 'queries.jsonl').stat().st_mtime_ns, 'Freeze timestamp after validation')
        rows = lines(OUT / 'queries.jsonl')
        require(report['validation_queries'] == 64 and report['validation_measurements'] == 128, 'Report validation counts differ')
        require(len(rows) == 128 and len({(r['repeat'], r['query_id']) for r in rows}) == 128, 'Validation count/uniqueness mismatch')
        require([(r['repeat'], r['query_id']) for r in rows] == [(repeat, c['query_id']) for repeat in range(2) for c in cases[64:]], 'Validation ordering differs')
        recall = statistics.mean(audit_row(r, frozen['chosen']['nprobe']) for r in rows)
        require(same_float(recall, report['recall']), 'Validation mean differs')
        require(histogram([r['served_ms'] for r in rows]) == report['served_ms'], 'Validation timing aggregate differs')
        require(len(report['passes']) == 2, 'Pass aggregate count differs')
        for repeat in range(2):
            part = [r for r in rows if r['repeat'] == repeat]
            value = report['passes'][repeat]
            require(value['repeat'] == repeat and value['served_ms'] == histogram([r['served_ms'] for r in part]) and
                    same_float(value['recall'], statistics.mean(r['recall'] for r in part)), 'Per-pass aggregate differs')
        for a, b in zip(rows[:64], rows[64:]):
            require(all(a[k] == b[k] for k in ('query_id', 'ids', 'scores', 'recall')) and a['stats']['entries'] == b['stats']['entries'], 'Passes differ')
        require(report['validation_target_met'] == (recall >= .98), 'Quality target reporting differs')
        require(report['served_p95_target_met'] == (report['served_ms']['p95'] <= 400), 'Latency target reporting differs')
        if not recovery:
            require(report['closed_loop']['requests'] == 128 and math.isfinite(report['closed_loop']['elapsed_seconds']) and
                    report['closed_loop']['elapsed_seconds'] > 0, 'Invalid closed-loop interval')
            require(same_float(report['closed_loop']['qps'], 128 / report['closed_loop']['elapsed_seconds']), 'Closed-loop QPS differs')
    else:
        require(len(report['calibrations']) == len(protocol['search']['probes']) and all(c['recall'] < .99 for c in report['calibrations']), 'Incomplete calibration failure')
        require(report['validation_measurements'] == 0 and not (OUT / 'queries.jsonl').exists(), 'Validation present after calibration failure')
    memory = read(OUT / 'terminal-memory.json')
    require(memory == report['memory'] and 0 < memory['memory.peak'] <= memory['memory.max'] <= 4_000_000_000, 'Terminal total-memory bound mismatch')
    require(memory['memory.swap.current'] == memory['memory.swap.max'] == 0, 'Swap observed')
    require(all(memory['memory.events'][k] == 0 for k in ('oom', 'oom_kill', 'oom_group_kill')), 'OOM observed')
    require(report['affinity'] == [5] and report['memory_includes_open_audit_and_close'], 'Affinity/closure evidence differs')
    eviction = read(OUT / 'pre-open-eviction.json')
    preparation = read(PROOF / 'preparation.json')
    index, residual, live = map(Path, (preparation['index'], preparation['residual'], preparation['live']))
    served = [preparation['base']] + [str(index / n) for n in ('meta.txt', 'anchors.bin', 'offs.bin', 'scale.bin')] + [
        str(residual / 'residual.meta'), str(residual / 'res512.bin'), str(live / 'base-tags.bin'), str(live / 'live.log'), str(live / 'ordered-fields.json')]
    require([f['path'] for f in eviction['files']] == served, 'Evicted file set differs')
    require(eviction['status'] == 'complete' and all(f['after']['resident_pages'] == 0 for f in eviction['files']), 'Pre-open cache not empty')
    for key in ('readers_before', 'readers_after'):
        guard = eviction[key]
        require(guard['status'] == 'complete' and guard['readers'] == guard['campaign_jobs'] == [], 'Reader guard failed')
        require(not any('cgroup' in row['denied'] and row['uid'] == guard['uid'] for row in guard['inaccessible_processes']), 'Campaign owner cgroup inaccessible')
    if recovery:
        # Re-read only the returned vectors, after all served timings. The worker's
        # original aggregate was replaced by its final error report; never invent it.
        vectors = np.load(PROOF / 'query-vectors.npy', allow_pickle=False)
        error = 0.
        with Path(preparation['base']).open('rb', buffering=0) as source:
            for row in calibration + rows:
                data = b''.join(os.pread(source.fileno(), 192, 8 + doc * 192) for doc in row['ids'])
                require(len(data) == 1920, 'Short independent recovery score read')
                values = np.frombuffer(data, '<f2').reshape(10, 96).astype('float64')
                values /= np.sqrt(np.einsum('ij,ij->i', values, values))[:, None]
                query = vectors[positions[row['query_id']]].astype('float64'); query /= np.linalg.norm(query)
                exact = np.einsum('ij,j->i', values, query, optimize=False)
                error = max(error, float(np.max(np.abs(exact - row['scores']))))
        report['score_max_absolute_error'] = error
        report['pre_open_eviction_seconds'] = eviction['elapsed_seconds']
        report['open_seconds'] = None
        report['closed_loop'] = None
    require(math.isfinite(report['score_max_absolute_error']) and 0 <= report['score_max_absolute_error'] <= 2e-6, 'Independent native-score audit failed')
    result = dict(status='raw_measurements_audited_terminal_binding_failed' if recovery else 'pass',
                  protocol_pass=not recovery, audited_ns=time.time_ns(), unit=unit, count=1_000_000_000, dimensions=96,
                  calibration_rows=len(calibration), validation_rows=len(rows), calibrations=recomputed,
                  untouched_validation_queries=64, excluded_pilot_queries=80, memory=memory,
                  selected=report.get('chosen'), source_sha256=sources,
                  hashes={str(p): sha(p) for p in (Path(__file__), OUT / 'report.json', OUT / 'calibration.jsonl',
                      PROOF / 'protocol.json', PROOF / 'truth.npz', PROOF / 'binding.json')},
                  limitations=['DEEP 96d on USB, distinct from semantic 113M 1024d',
                              'Single-client search; this audit adds no ingestion or distributed throughput claim',
                              'Recovery re-read returned vectors for independent score checks only after all served timings' if recovery else
                              'Score rereads were performed by sealed worker after measured timings, not replayed here',
                              'Reader exclusion is point-in-time and access-limited; inaccessible processes are disclosed'])
    if rows:
        result['hashes'][str(OUT / 'queries.jsonl')] = sha(OUT / 'queries.jsonl')
    if recovery:
        report['status'] = result['status']
        report['protocol_pass'] = False
        report['preserved_failed_report'] = str(OUT / 'report.json')
        report['exception'] = 'Only reserved uint64 in64-byte live journal header bound to metadata header hash on initial native open; all other bound artifacts unchanged'
        report['lost_aggregates_not_reconstructed'] = ['open_seconds', 'closed_loop.elapsed_seconds', 'closed_loop.qps']
        result['header_binding_diagnostic'] = str(W / 'full1b-launch-20261210-a1/live-header-binding-diagnostic.json')
        path = W / 'full1b-launch-20261210-a1/recovered-measurements.json'
        with path.open('x') as stream:
            json.dump(report, stream, indent=2, allow_nan=False); stream.write('\n'); stream.flush(); os.fsync(stream.fileno())
        result['hashes'][str(path)] = sha(path)
    destination = W / 'full1b-launch-20261210-a1/audit.json'
    with destination.open('x') as stream:
        json.dump(result, stream, indent=2, allow_nan=False); stream.write('\n'); stream.flush(); os.fsync(stream.fileno())
    print(json.dumps({k: result[k] for k in ('status', 'calibration_rows', 'validation_rows', 'selected')}))


if __name__ == '__main__':
    main()
