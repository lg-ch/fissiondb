"""Offline descriptive reader-load overlap analysis; never runs a benchmark.

Only completed trial JSON evidence is read. Interval association is not a causal
estimate: query mix, generation size, caching and writer work can all differ.
"""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import statistics
import time


def distribution(values):
    values = sorted(float(x) for x in values)
    assert all(math.isfinite(x) and x >= 0 for x in values)
    return {'count': len(values), 'median_ms': statistics.median(values) if values else None,
            'p95_ms': values[math.ceil(.95 * len(values)) - 1] if values else None,
            'max_ms': max(values) if values else None}


def intersects(start, end, intervals):
    """Half-open intervals: touching a boundary alone is not overlap."""
    assert end >= start
    return any(start < high and end > low for low, high in intervals)


def coverage(rows, expected):
    observed = sorted({int(row['ordinal']) for row in rows})
    return {'queries': len(rows), 'distinct_ordinals': len(observed),
            'ordinals': observed, 'missing_from_observed_full_panel': sorted(set(expected)-set(observed)),
            'covers_observed_64_query_panel': len(expected) == 64 and observed == expected}


class Evidence:
    def __init__(self):
        self.inputs = {}

    def read(self, path, *, lines=False, expected_sha=None):
        path = Path(path).resolve()
        data = path.read_bytes()
        checksum = hashlib.sha256(data).hexdigest()
        if expected_sha is not None:
            assert checksum == expected_sha, ('Input SHA mismatch', str(path))
        self.inputs[str(path)] = {'path': str(path), 'bytes': len(data), 'sha256': checksum}
        return [json.loads(row) for row in data.splitlines() if row.strip()] if lines else json.loads(data)


def analyze(run):
    run = Path(run).resolve()
    evidence = Evidence()
    config = evidence.read(run/'config.json')
    report = evidence.read(run/'report.json')
    reader_report = evidence.read(run/'reader-report.json')
    assert report['status'].startswith('complete') and reader_report['status'] == 'complete'
    assert not (run/'failed.json').exists() and not (run/'reader-failed.json').exists()
    queries = evidence.read(run/'queries.jsonl', lines=True)
    transitions = evidence.read(run/'reader-transitions.jsonl', lines=True)
    exports = evidence.read(run/'exports.jsonl', lines=True)
    assert queries and [q['sequence'] for q in queries] == list(range(len(queries)))
    assert len(queries) == reader_report['queries']
    expected = sorted({int(q['ordinal']) for q in queries})
    assert len(expected) == 64, 'Expected exactly 64 observed validation ordinals'
    generations = list(range(1, config['cycles']+2))
    assert sorted({q['generation'] for q in queries}) == generations
    assert [row['generation'] for row in exports] == generations
    started, loaded, activated = {}, {}, {}
    for row in transitions:
        target = {'load_started': started, 'loaded': loaded, 'activated': activated}.get(row['event'])
        if target is not None:
            generation = row['generation']
            assert generation not in target, ('Duplicate transition', row['event'], generation)
            target[generation] = row
    assert sorted(started) == sorted(loaded) == sorted(activated) == generations
    intervals = []
    loading = []
    for generation in generations:
        start, end = started[generation]['time_ns'], loaded[generation]['time_ns']
        assert start <= end <= activated[generation]['time_ns']
        assert loaded[generation]['native']['generation'] == generation
        interval = {'generation': generation, 'start_ns': start, 'end_ns': end,
                    'wall_seconds': (end-start)/1e9, 'asynchronous': generation > 1}
        loading.append(interval)
        if generation > 1:
            intervals.append((start, end))
    assert all(a[1] <= b[0] for a, b in zip(intervals, intervals[1:]))
    gaps = {}
    for position, row in enumerate(queries):
        assert row['start_ns'] <= row['end_ns']
        if position:
            previous = queries[position-1]
            assert previous['end_ns'] <= row['start_ns'], 'Expected a single sequential query stream'
            gap = (row['end_ns']-previous['end_ns'])/1e6
            assert abs(gap-row['response_gap_ms']) < 1e-6
            gaps[row['sequence']] = {
                'milliseconds': gap,
                'pre_query_delay_ms': (row['start_ns']-previous['end_ns'])/1e6,
                'overlaps_load': intersects(previous['end_ns'], row['end_ns'], intervals)}
        else:
            assert row['response_gap_ms'] == 0

    def summarize(rows):
        summary = {'coverage': coverage(rows, expected), 'query_latency_ms': distribution([q['total_ms'] for q in rows]),
                   'observed_query_wall_ms': distribution([(q['end_ns']-q['start_ns'])/1e6 for q in rows])}
        for overlap, label in ((True, 'overlapping_async_load'), (False, 'without_async_load_overlap')):
            selected = [q for q in rows if intersects(q['start_ns'], q['end_ns'], intervals) == overlap]
            summary[label] = {'coverage': coverage(selected, expected),
                              'query_latency_ms': distribution([q['total_ms'] for q in selected])}
        selected_gaps = [gaps[q['sequence']] for q in rows if q['sequence'] in gaps]
        summary['response_gap_ms'] = distribution([g['milliseconds'] for g in selected_gaps])
        summary['pre_query_delay_ms'] = distribution([g['pre_query_delay_ms'] for g in selected_gaps])
        summary['gaps_overlapping_async_load_ms'] = distribution([g['milliseconds'] for g in selected_gaps if g['overlaps_load']])
        summary['gaps_without_async_load_overlap_ms'] = distribution([g['milliseconds'] for g in selected_gaps if not g['overlaps_load']])
        return summary

    window_start, window_end = report['clock_t0_ns'], report['final_first_response_ns']
    active = [q for q in queries if window_start <= q['start_ns'] <= window_end]
    assert len(active) == report['queries_in_offered_to_final_visibility_interval']
    assert distribution([q['total_ms'] for q in active]) == report['query_latency_in_offered_to_final_visibility_interval']
    per_generation = []
    for entry in exports:
        generation = entry['generation']
        manifest = evidence.read(entry['manifest'], expected_sha=entry['manifest_sha256'])
        assert manifest['generation'] == generation and manifest['native'] == entry['native']
        assert loaded[generation]['manifest_sha256'] == entry['manifest_sha256']
        checkpoint_ref = manifest.get('writer_checkpoint')
        checkpoint = None
        if checkpoint_ref is not None:
            checkpoint = evidence.read(checkpoint_ref['path'], expected_sha=checkpoint_ref['sha256'])
            assert checkpoint['generation'] == generation
            assert abs(checkpoint['wall_seconds']-(checkpoint['ended_ns']-checkpoint['started_ns'])/1e9) < 1e-9
        native = manifest['native']
        row = loaded[generation]
        gen_queries = [q for q in queries if q['generation'] == generation]
        assert all(q['manifest_sha256'] == entry['manifest_sha256'] for q in gen_queries)
        assert coverage(gen_queries, expected)['covers_observed_64_query_panel']
        assert len(gen_queries) == reader_report['queries_by_generation'][str(generation)]
        assert abs(loading[generation-1]['wall_seconds']-row['opening_seconds']-row['validation_seconds']) < 1e-8
        per_generation.append({
            'generation': generation, 'insertions': manifest['insertions'],
            'queries': summarize(gen_queries),
            'reader_load': loading[generation-1] | {
                'opening_seconds': row['opening_seconds'], 'validation_seconds': row['validation_seconds'],
                'logical_replay_seconds': row['native']['logical_replay_ns']/1e9,
                'native': row['native'], 'derived_live_rows_file_bytes': row['live_rows_bytes_after_open'],
                'open_loader_thread_io_delta': row['open_thread_io_delta'],
                'activation_delay_after_loaded_seconds': (activated[generation]['time_ns']-row['time_ns'])/1e9,
                'old_bank_close_seconds': activated[generation].get('old_bank_close_seconds')},
            'publication': {
                'initial_outside_offered_interval': generation == 1,
                'fission_drain_seconds': (manifest['drain_ended_ns']-manifest['drain_started_ns'])/1e9,
                'writer_checkpoint': None if checkpoint is None else {
                    'path': checkpoint_ref['path'], 'sha256': checkpoint_ref['sha256'],
                    'started_ns': checkpoint['started_ns'], 'ended_ns': checkpoint['ended_ns'],
                    'wall_seconds': checkpoint['wall_seconds'],
                    'included_in_offered_clock': checkpoint['included_in_offered_clock']},
                'native_export': native}})
    return {
        'format': 'fission-reader-load-descriptive-analysis-v1', 'status': 'complete',
        'created_unix_ns': time.time_ns(), 'run_directory': str(run), 'trial': config['trial'],
        'inputs': sorted(evidence.inputs.values(), key=lambda row: row['path']),
        'analyzer': {'path': str(Path(__file__).resolve()),
                     'sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest()},
        'definitions': {
            'query_latency': 'Raw total_ms, including filter preparation; the separate observed wall includes call wrapper overhead.',
            'asynchronous_loading': 'Generation > 1 half-open [load_started.time_ns, loaded.time_ns); includes index opening plus context and target checks.',
            'overlap': 'Any positive intersection of query [start_ns,end_ns) with a loading interval. A query is counted once.',
            'quantiles': 'Median and nearest-rank p95, ceil(0.95*n); empty subsets report null.',
            'offered_window_selection': 'Same rule as original report: clock_t0_ns <= query.start_ns <= final_first_response_ns.',
            'response_gap': 'Consecutive response end times; first artificial zero excluded. Gap overlap uses its whole interval, independently of query overlap.',
            'gap_window_selection': 'A gap belongs to a scope when its ending query belongs to that scope; its earlier endpoint can precede the scope.',
            'coverage': 'Compared with the union of 64 ordinals observed in this raw stream; this is descriptive coverage, not independent validation of the frozen query panel.',
            'logical_replay': 'Native replay-loop time excludes final rows fsync and other opening work; opening_seconds includes that work.',
            'derived_rows': 'Logical file size after open; not measured physical bytes written.',
            'io_counters': 'Deltas from /proc/self/task/<loader TID>/io around open_index only, excluding later context creation and target checks. rchar/wchar count syscall bytes, not physical storage traffic. read_bytes/write_bytes are Linux task I/O accounting, not unique-file bytes, total-device traffic, or durability proof; cache/readahead/writeback and attribution matter. Counters are retained separately and must not be added together.',
            'causality': 'Observational association only: query mix, generation size, cache state, writer activity and reclaim differ. No loading-causes-latency claim, randomized control, or 1B extrapolation.',
            'missing_checkpoint': 'Null means no per-publication writer checkpoint receipt in this protocol; it does not assert absence of all checkpoints.'},
        'observed_panel_ordinals': expected, 'loading_intervals': loading,
        'all_queries': summarize(queries),
        'offered_to_final_visibility': {'start_ns': window_start, 'end_ns': window_end, **summarize(active)},
        'per_generation': per_generation,
        'checks': {'sequential_single_stream': True, 'query_counts_match_reader_report': True,
                   'active_latency_matches_original_report': True, 'generation_manifests_sha_verified': True,
                   'all_generations_cover_observed_64_panel': True, 'no_workload_started': True}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-dir', required=True, type=Path)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    result = analyze(args.run_dir)
    output = args.output or args.run_dir/'read-latency-analysis.json'
    with output.open('x') as stream:
        json.dump(result, stream, sort_keys=True, indent=2, allow_nan=False)
        stream.write('\n'); stream.flush(); os.fsync(stream.fileno())
    print(json.dumps({'output': str(output.resolve()), 'sha256': hashlib.sha256(output.read_bytes()).hexdigest(),
                      'trial': result['trial'], 'queries': result['all_queries']['coverage']['queries']}))


if __name__ == '__main__':
    main()
