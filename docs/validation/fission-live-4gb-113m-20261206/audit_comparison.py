"""Independent read-only 4GB graph/mask comparison. Never launches measurements.

Run only after both ingestion/oracle/journal audits have finished. Missing
evidence produces an explicit incomplete result; failed checks produce failure.
The optional --require-crud also requires the graph run's crash/CRUD evidence.
"""
import argparse
from collections import defaultdict
from contextlib import ExitStack
import ctypes as C
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import statistics
import struct

import numpy as np

HERE = Path(__file__).resolve().parent
ORDER = ['graph-only', 'graph-mask']
GRAPH = HERE.with_name('fission-frozen-graph-113m-20261206')
PROTOTYPE = HERE.with_name('fission-frozen-filter-mask-20261206')
GRAPH_SHA = 'eb817fbe46c7ee8eb5464ae994d86ccfe357b2f700ff32445a90e339b200978a'
MASK_SHA = '0ad97c2222ae2286f28dba51c0698954d1f45b6dee7e4cbe7fcc46f3294bd79a'
PROTOTYPE_SHA = 'ce95dde9fa8bc1beb28afa66195e92ae53afbdf17ada044a60a91698ee1efda1'
PRIOR_MANIFEST_SHA256 = 'a1bde5e6e7d857c3b957e5c6e152ec18100c26c21edd5118ae67c706c153580a'


def sha(path):
    digest=hashlib.sha256()
    with Path(path).open('rb') as stream:
        while chunk:=stream.read(1024*1024):digest.update(chunk)
    return digest.hexdigest()


def distribution(values):
    ordered = sorted(map(float, values))
    if not ordered:
        return None
    return {'count': len(ordered), 'median_ms': statistics.median(ordered),
            'p95_ms': ordered[math.ceil(.95 * len(ordered)) - 1], 'max_ms': ordered[-1]}


def recall_summary(rows):
    grouped = defaultdict(list)
    for row in rows:
        grouped[row['ordinal']].append(row['recall10'])
    per_query = [{'ordinal': key, 'calls': len(values), 'mean_recall10': statistics.mean(values)}
                 for key, values in sorted(grouped.items())]
    return {'calls': len(rows), 'distinct_queries': len(per_query),
            'complete_64_query_panel': len(per_query) == 64,
            'call_weighted_recall10': statistics.mean(row['recall10'] for row in rows) if rows else None,
            'equal_query_mean_recall10': statistics.mean(row['mean_recall10'] for row in per_query) if per_query else None,
            'per_query': per_query,
            'latency': distribution(row['total_ms'] for row in rows)}


class Audit:
    def __init__(self):
        self.failures, self.missing, self.proofs, self.memories = [], [], {}, []
        self.panels, self.launch_case_hash_omissions = {}, []

    def check(self, condition, message):
        if not condition:
            self.failures.append(message)

    def read(self, path, *, lines=False):
        path = Path(path)
        if not path.is_file():
            self.missing.append(str(path))
            return None
        data = path.read_bytes()
        self.proofs[str(path)] = {'sha256': hashlib.sha256(data).hexdigest(), 'bytes': len(data)}
        return [json.loads(line) for line in data.splitlines()] if lines else json.loads(data)

    def memory(self, value, origin):
        if isinstance(value, dict):
            if 'memory.max' in value and 'memory.events' in value:
                try:
                    events = value['memory.events']
                    if isinstance(events, str):
                        events = dict(line.split() for line in events.splitlines())
                    item = {key: int(value[key]) for key in ('memory.max', 'memory.peak', 'memory.swap.max', 'memory.swap.current')}
                    item.update(origin=origin, oom={key: int(events[key]) for key in ('oom', 'oom_kill', 'oom_group_kill')},
                                rss_peak_bytes=int(value.get('rss_peak_bytes', 0)))
                    self.check(4_000_000_000-4096 < item['memory.max'] <= 4_000_000_000, origin + ': memory limit')
                    self.check(0 < item['memory.peak'] <= item['memory.max'], origin + ': memory peak')
                    self.check(item['memory.swap.max'] == item['memory.swap.current'] == 0, origin + ': swap')
                    self.check(all(v == 0 for v in item['oom'].values()), origin + ': OOM')
                    self.memories.append(item)
                except (KeyError, ValueError, TypeError) as error:
                    self.failures.append(origin + ': invalid memory evidence ' + str(error))
            for key, nested in value.items():
                self.memory(nested, origin + '/' + key)
        elif isinstance(value, list):
            for i, nested in enumerate(value):
                self.memory(nested, origin + '/' + str(i))

    def phase(self, run, phase, expected_crash=False):
        started = self.read(run / f'started-{phase}-a1.json')
        final = self.read(run / f'final-{phase}-a1.json')
        launch = self.read(run / f'launch-{phase}-a1.json')
        if started and final and launch:
            a, b = started['properties'], final['properties']
            self.check(a['InvocationID'] == b['InvocationID'], str(run) + ': invocation changed ' + phase)
            self.check(b['MainPID'] == '0' and b['SubState'] != 'running', str(run) + ': phase active ' + phase)
            self.check(b['Result'] == ('signal' if expected_crash else 'success') and
                       b['ExecMainStatus'] == ('9' if expected_crash else '0'), str(run) + ': exit ' + phase)
            self.check(4_000_000_000-4096 < int(b['MemoryMax']) <= 4_000_000_000 and b['MemorySwapMax'] == '0', str(run) + ': unit memory ' + phase)
            self.check(started['unit'] == final['unit'] == launch['unit'], str(run) + ': unit identity ' + phase)
            for key in ('AllowedCPUs', 'CPUAffinity'):
                self.check(b[key].strip() in ('5 6', '5-6'), str(run) + ': CPU affinity ' + phase)
        return launch


def authenticate_cases(audit, path):
    """Use prior published proof plus a later capture, never backdate a hash."""
    path = str(path)
    if path in audit.panels:
        return audit.panels[path]['cases']
    prior = HERE.parents[1] / 'docs/validation/fission-live-113m-20261205'
    manifest = audit.read(prior / 'manifest.json')
    names = ('independent-measurement-review.json', 'build-a1/predicate-verification.json',
             'final-source-verification.json', 'cases.json')
    published = {name: audit.read(prior / name) for name in names}
    shared = audit.read(GRAPH / 'shared-inputs-identity.json')
    current = audit.read(path)
    if manifest is None or shared is None or current is None or any(v is None for v in published.values()):
        return None
    audit.check(sha(prior / 'manifest.json') == PRIOR_MANIFEST_SHA256, 'Prior published manifest differs from pinned SHA')
    inventory = {item['path']: item for item in manifest['files']}
    for name in names:
        audit.check(name in inventory and sha(prior / name) == inventory[name]['sha256'], 'Prior panel evidence changed: ' + name)
    digest = sha(path)
    review = published['independent-measurement-review.json']
    predicate = published['build-a1/predicate-verification.json']
    historical = published['final-source-verification.json']
    audit.check(review['status'] == historical['status'] == 'pass' and predicate['status'] == 'complete', 'Prior panel verification failed')
    audit.check(digest == inventory['cases.json']['sha256'] == review['inputs']['cases.json']['sha256'] == predicate['cases_sha256'],
                'Current cases differ from independently published pre-campaign panel')
    captured = [item for item in shared['files'] if item['path'] == path]
    previous = [item for item in historical['immutable_source_identities_unchanged'] if item['path'] == path]
    audit.check(len(captured) == len(previous) == 1, 'Cases identity evidence missing or ambiguous')
    if not captured or not previous:
        return None
    captured, previous = captured[0], previous[0]
    st = Path(path).stat()
    audit.check(captured['sha256'] == digest and captured['bytes'] == st.st_size == previous['size'], 'Supplementary cases content/size mismatch')
    audit.check(captured['mtime_ns'] == st.st_mtime_ns == previous['mtime_ns'] and
                captured['ctime_ns'] == st.st_ctime_ns == previous['ctime_ns'] and
                (st.st_dev, st.st_ino) == (previous['device'], previous['inode']), 'Cases identity changed since prior published verification')
    audit.panels[path] = {'cases': current, 'path': path, 'sha256': digest,
        'prior_manifest_sha256': PRIOR_MANIFEST_SHA256, 'prior_review_utc': review['reviewed_at_utc'],
        'supplementary_capture_utc': shared['utc'],
        'limitation': 'The supplementary capture was made during the previous 2GB first baseline and predates this 4GB campaign. Prior published panel hash plus unchanged identity authenticate the panel; this campaign separately hashes cases before every launch.'}
    return current


def snapshot_temporal_bounds(base, boundaries, batches, row):
    """Necessary linearizability bounds from the independently recorded ledger.

    ACKs completed before invocation MUST be visible. Batches that had not even
    started when the query returned cannot be visible. An overlapping batch may
    be either visible or absent; publication can precede its ACK timestamp.
    Count and authoritative journal offset must describe the same legal prefix.
    """
    lower = base + sum(batch['count'] for batch in batches
                       if batch['ack_monotonic'] <= row['start_monotonic'])
    upper = base + sum(batch['count'] for batch in batches
                       if batch['start_monotonic'] <= row['end_monotonic'])
    snapshot = row['stats']['snapshot']
    lower_journal, upper_journal = boundaries[lower], boundaries[upper]
    return {'lower_count':lower, 'upper_count':upper,
            'lower_journal_bytes':lower_journal, 'upper_journal_bytes':upper_journal,
            'count_within_ack_interval':lower <= snapshot['count'] <= upper,
            'journal_within_ack_interval':lower_journal <= snapshot['journal_bytes'] <= upper_journal,
            'journal_matches_snapshot_count':snapshot['journal_bytes'] == boundaries.get(snapshot['count'])}


def inspect_run(audit, campaign, entry):
    run = HERE / 'runs' / entry['name']
    required = {'config': 'config.json', 'choice': 'choice-before-validation.json',
                'initial': 'initialization.json', 'report': 'ingestion/report.json',
                'oracle_audit': 'ingestion/audit.json', 'journal_audit': 'ingestion/journal-audit.json',
                'oracle_proof': 'live-oracle-proof.json', 'warmup': 'ingestion/warmup.jsonl', 'queries': 'ingestion/queries.jsonl',
                'checked': 'ingestion/audited-queries.jsonl', 'batches': 'ingestion/batches.jsonl'}
    values = {key: audit.read(run / name, lines=name.endswith('.jsonl')) for key, name in required.items()}
    launches = [audit.phase(run, phase) for phase in ('initialize', 'ingestion', 'oracle', 'journal-audit')]
    if any(value is None for value in values.values()) or any(value is None for value in launches):
        return None
    config, report, oracle = values['config'], values['report'], values['oracle_audit']
    cases = authenticate_cases(audit, config['cases'])
    if cases is None:
        return None
    panel = cases['cases'][0]['queries']
    n = config['initial_plan']['live_insertions']
    audit.check(sha(run / 'config.json') == entry['config_sha256'], entry['name'] + ': frozen config changed')
    audit.check(report['status'] == 'complete' and oracle['status'] == values['journal_audit']['status'] == 'pass', entry['name'] + ': phase result')
    audit.check(report['inserted'] == n == 65536 and report['batch_size'] == 256, entry['name'] + ': insertion counts')
    audit.check(report['choice'] == {'nprobe': 12288, 'rerank': 400}, entry['name'] + ': query config')
    audit.check(config['native_library_sha256'] == entry['native_library_sha256'], entry['name'] + ': library config')
    audit.check(config['routing']['ef'] == campaign['profile_ef'] == 128, entry['name'] + ': routing EF')
    audit.check(config['routing']['degree'] == 32 and config['routing']['build_ef'] == 192, entry['name'] + ': graph profile')
    audit.check(config['memory_max'] == 4_000_000_000 and config['memory_swap_max'] == 0 and
                config['search_cpus'] == [5,6] and config['query_context_memory_bytes'] == 1_000_000_000,
                entry['name'] + ': fixed resources')
    audit.check(config['exact_filter_mask'] == (entry['mode'] == 'graph-mask') and
                report['exact_filter_mask_enabled'] == config['exact_filter_mask'], entry['name'] + ': mask mode')
    audit.check(config['initial_plan']['validation_adaptation'] is False and config['minimum_total_queries']==128 and
                config['protocol']['search_threads']==config['protocol']['ingest_threads']==1,
                entry['name'] + ': no validation adaptation and fixed threads')
    audit.check(report['query_context_memory_bytes'] == config['query_context_memory_bytes'], entry['name'] + ': actual context memory')
    audit.check(values['choice']['no_validation_adaptation'] is True and values['choice']['chosen_probes'] == 12288 and
                values['choice']['rerank'] == 400, entry['name'] + ': frozen choice')
    for launch in launches:
        fingerprints = {p['path']: p['sha256'] for p in launch['sources']}
        audit.check(fingerprints.get(config['native_library']) == entry['native_library_sha256'], entry['name'] + ': launch library mismatch')
        audit.check(fingerprints.get(str(run / 'config.json')) == entry['config_sha256'], entry['name'] + ': launch config mismatch')
        if config['cases'] in fingerprints:
            audit.check(fingerprints[config['cases']] == sha(config['cases']), entry['name'] + ': launch filter cases mismatch')
        else:
            audit.check(False, entry['name'] + ': new 4GB launch must bind cases hash')
    for key in ('all_ids_admissible_and_unique', 'snapshot_cardinalities_exact', 'journal_offsets_match_acknowledged_batches',
                'trace_sequences_contiguous_and_panel_order_exact'):
        audit.check(oracle.get(key) is True, entry['name'] + ': oracle flag ' + key)
    audit.check(oracle['maximum_returned_score_error_vs_float64'] < 2e-6, entry['name'] + ': score error')
    audit.check(oracle['raw_sha256'] == sha(run / 'ingestion/queries.jsonl'), entry['name'] + ': audited raw hash')
    journal = values['journal_audit']
    audit.check(journal['insertions_verified'] == journal['normalized_vectors_bit_identical'] == n and
                journal['acknowledged_batches_verified'] == 256, entry['name'] + ': complete journal/vector coverage')
    audit.check(journal['ledger_sha256'] == sha(run / 'ingestion/batches.jsonl'), entry['name'] + ': audited ledger hash')
    for key in ('all_ids_contiguous', 'all_checksums_exact', 'all_metadata_exact',
                'all_idempotency_tokens_and_payload_digests_exact', 'routing_previous_chains_exact',
                'exclusive_native_writer_excluded_by_shared_directory_and_journal_locks'):
        audit.check(journal.get(key) is True, entry['name'] + ': journal flag ' + key)
    for key in ('initial', 'report', 'oracle_audit', 'journal_audit', 'oracle_proof'):
        audit.memory(values[key], entry['name'] + '/' + required[key])
    for phase in ('initialization.json', 'ingestion/report.json', 'ingestion/audit.json', 'ingestion/journal-audit.json'):
        audit.check(any(m['origin'].startswith(entry['name'] + '/' + phase) for m in audit.memories), entry['name'] + ': missing memory ' + phase)

    raw, checked, batches = values['queries'], values['checked'], values['batches']
    mask_check = verify_mask_sequence(audit, values['warmup'] + raw, config['exact_filter_mask'], entry['name'])
    audit.check(report['mask_stats_after_warmup'] == values['warmup'][-1]['frozen_filter_mask_stats'] and
                report['mask_stats_final'] == raw[-1]['frozen_filter_mask_stats'], entry['name'] + ': reported mask snapshots')
    audit.check(len(raw) == len(checked) == oracle['queries'] and len(raw) >= 128 and len(raw) % 64 == 0, entry['name'] + ': query count')
    audit.check(len(batches) == 256, entry['name'] + ': batch count')
    base = config['corpus_count']
    boundaries = {base: 64}
    for i, batch in enumerate(batches):
        audit.check(batch['source_first'] == i * 256 and batch['count'] == 256 and
                    batch['ids_first'] == base + i * 256 and batch['allocated_count'] == base + (i + 1) * 256,
                    entry['name'] + ': batch IDs ' + str(i))
        boundaries[batch['allocated_count']] = batch['journal_bytes']
        audit.check(batch['start_monotonic'] < batch['ack_monotonic'] and
                    (i == 0 or batch['start_monotonic'] >= batches[i-1]['ack_monotonic']),
                    entry['name'] + ': sequential ACK timestamps ' + str(i))
    times = report['producer_times']
    audit.check(times['started'] < times['last_ack'] <= times['finished'] <= times['drain_started'] <= times['drain_finished'], entry['name'] + ': writer timeline')
    audit.check(times['last_ack'] == batches[-1]['ack_monotonic'] and times['started'] <= batches[0]['start_monotonic'],
                entry['name'] + ': writer interval bound to ledger')
    elapsed = times['finished'] - times['started']
    drained = times['drain_finished'] - times['started']
    audit.check(math.isclose(elapsed, report['ingestion_seconds'], abs_tol=1e-8), entry['name'] + ': ACK elapsed')
    audit.check(math.isclose(drained, report['ingestion_including_immediate_split_drain_seconds'], abs_tol=1e-8), entry['name'] + ': drain elapsed')
    audit.check(math.isclose(report['vectors_per_second'], n / elapsed, rel_tol=1e-10), entry['name'] + ': ACK rate')
    audit.check(math.isclose(report['vectors_per_second_including_split_drain'], n / drained, rel_tol=1e-10), entry['name'] + ': drain rate')
    delta = report['routing_ingestion_delta']
    audit.check(delta['rows'] == n and delta['calls'] == 256 and delta['graph_rows'] + delta['scan_rows'] == n, entry['name'] + ': routing counts')
    audit.check(delta['graph_rows'] == n, entry['name'] + ': routing used')
    audit.check(delta['scan_rows'] == 0, entry['name'] + ': graph routing fallback')
    audit.check(delta['build_calls'] == delta['build_ns'] == 0, entry['name'] + ': graph built inside ingestion')
    audit.check(report['final_stats']['fission']['pending_cells'] == report['final_stats']['fission']['preparing'] == 0, entry['name'] + ': unfinished split drain')

    truth_path, live_path = Path(config['truth']), run / 'live-oracle.npz'
    if not live_path.is_file():
        audit.missing.append(str(live_path)); return None
    audit.proofs[str(live_path)] = {'sha256': sha(live_path), 'bytes': live_path.stat().st_size}
    audit.proofs[str(truth_path)] = {'sha256': sha(truth_path), 'bytes': truth_path.stat().st_size}
    audit.check(sha(live_path) == values['oracle_proof']['npz_sha256'], entry['name'] + ': live oracle hash')
    audit.check(sha(truth_path) == values['oracle_proof']['frozen_truth_sha256'], entry['name'] + ': frozen oracle hash')
    with np.load(truth_path, allow_pickle=False) as ts, np.load(live_path, allow_pickle=False) as ls:
        t = {key: ts[key] for key in ts.files}
        l = {key: ls[key] for key in ls.files}
        selected = np.flatnonzero(t['splits'] == 'validation').tolist()
        audit.check(len(selected) == 64, entry['name'] + ': validation panel')
        audit.check([row['query_id'] for row in panel] == list(t['query_ids']), entry['name'] + ': cases/truth query panel')
        calibration = np.flatnonzero(t['splits'] == 'calibration').tolist()
        audit.check([row['ordinal'] for row in values['warmup']] == calibration and len(calibration) == 16,
                    entry['name'] + ': warmup calibration panel')
        audit.check(all(row['stats']['snapshot']['count'] == base for row in values['warmup']), entry['name'] + ': writes during warmup')
        audit.check(all(row['query_id'] == panel[row['ordinal']]['query_id'] and row['predicate'] == panel[row['ordinal']]['id']
                        for row in values['warmup']), entry['name'] + ': warmup predicate/query identity')
        audited_rows = []
        for i, (row, proof) in enumerate(zip(raw, checked)):
            ordinal = row['ordinal']; snap = row['stats']['snapshot']
            audit.check(row['sequence'] == proof['sequence'] == i and ordinal == proof['ordinal'] == selected[i % 64], entry['name'] + ': query sequence ' + str(i))
            audit.check(row['query_id'] == panel[ordinal]['query_id'] and row['predicate'] == panel[ordinal]['id'] and
                        row['stats']['probes'] == 12288, entry['name'] + ': frozen predicate/query/probes ' + str(i))
            audit.check(snap['count'] in boundaries and snap['journal_bytes'] == boundaries.get(snap['count']), entry['name'] + ': query snapshot ' + str(i))
            temporal = snapshot_temporal_bounds(base, boundaries, batches, row)
            audit.check(temporal['count_within_ack_interval'] and temporal['journal_within_ack_interval'] and
                        temporal['journal_matches_snapshot_count'], entry['name'] + ': temporally impossible snapshot ' + str(i))
            included = l['eligible'][ordinal] & (l['ids'] < snap['count'])
            cardinality = int(t['eligible_counts'][0, ordinal]) + int(included.sum())
            audit.check(snap['filter_cardinality'] == proof['filter_cardinality'] == cardinality and snap['deleted_count'] == 0,
                        entry['name'] + ': independent cardinality ' + str(i))
            if config['exact_filter_mask']:
                audit.check(row['frozen_filter_mask_stats']['last_selected_frozen'] == int(t['eligible_counts'][0,ordinal]),
                            entry['name'] + ': mask frozen cardinality ' + str(i))
            merged = list(zip(t['scores'][0, ordinal].astype(float), t['ids'][0, ordinal].astype(int)))
            merged.extend(zip(l['scores'][ordinal, included].astype(float), l['ids'][included].astype(int)))
            merged.sort(key=lambda hit: (-hit[0], hit[1])); exact = [int(doc) for _, doc in merged[:10]]
            recall = len(set(row['ids']) & set(exact)) / 10
            audit.check(exact == proof['oracle_ids'] and recall == proof['recall10'], entry['name'] + ': independent recall ' + str(i))
            audit.check(row['start_monotonic'] < row['end_monotonic'] and math.isfinite(row['total_ms']) and row['total_ms'] > 0,
                        entry['name'] + ': query timestamps ' + str(i))
            audited_rows.append(dict(ordinal=ordinal, recall10=recall, total_ms=row['total_ms'],
                start=row['start_monotonic'], end=row['end_monotonic'], legacy_flag=row['writer_active_at_start']))
    score_check = verify_ingestion_hits(audit, config, t, panel, raw, journal, entry['name'])
    groups = {'all': audited_rows,
              'starts_during_writer': [r for r in audited_rows if times['started'] <= r['start'] < times['last_ack']],
              'overlaps_writer': [r for r in audited_rows if r['start'] < times['last_ack'] and r['end'] > times['started']],
              'after_last_ack': [r for r in audited_rows if r['start'] >= times['last_ack']],
              'legacy_writer_flag': [r for r in audited_rows if r['legacy_flag']]}
    seconds = {k: delta[k + '_ns'] / 1e9 for k in ('normalization', 'route', 'append')}
    instrumented = sum(seconds.values())
    return {'name': entry['name'], 'mode': entry['mode'], 'config': config,
            'source_identities': values['initial']['source_identities_before_and_after'],
            'content_proofs': {key: journal[key] for key in ('stored_vectors_sha256', 'metadata_records_sha256',
                             'receipts_sha256', 'source_prefix_sha256', 'base_tags_header_sha256')},
            'inserted': n, 'ack_seconds': elapsed, 'ack_plus_drain_seconds': drained,
            'ack_vectors_per_second': n / elapsed, 'ack_plus_drain_vectors_per_second': n / drained,
            'opening_seconds': report['opening_seconds'], 'preparation_seconds': report['routing_preparation']['wall_seconds'],
            'graph_owned_bytes': report['routing_final']['owned_bytes'], 'routing_counters': delta,
            'mask_path_checks': mask_check, 'independent_score_checks': score_check,
            'stage_seconds': seconds, 'stage_share_of_instrumented': {k: v / instrumented for k, v in seconds.items()},
            'stage_share_of_ack_wall': {k: v / elapsed for k, v in seconds.items()},
            'native_timed_fraction_of_batch_ack_sum': instrumented / (sum(b['ack_ms'] for b in batches) / 1000),
            'snapshot_temporal_checks': {'queries':len(raw), 'rule':'ACKs before start <= snapshot prefix <= batches started before end; journal offset bound to same prefix'},
            'query_groups': {key: recall_summary(rows) for key, rows in groups.items()}, '_rows': groups, '_raw': raw}


def verify_mask_sequence(audit, rows, enabled, origin, *, starts_at_one=True):
    previous = None
    for number, row in enumerate(rows):
        counters = row.get('frozen_filter_mask_stats')
        if not enabled:
            audit.check(counters is None, origin + ': baseline exposes mask stats')
            continue
        if not isinstance(counters, dict):
            audit.check(False, origin + ': missing mask evidence'); continue
        fields = ('owned_bytes','mask_queries','budget_fallback_filtered_queries','unfiltered_queries',
                  'mask_checked_entries','roaring_checked_entries','build_ns','last_selected_frozen','required_bytes')
        audit.check(set(counters) == set(fields) and all(type(counters.get(k)) is int and counters[k] >= 0 for k in fields),
                    origin + ': invalid mask counters')
        audit.check(counters['owned_bytes'] == counters['required_bytes'] == 14_190_096, origin + ': mask allocation')
        audit.check(counters['budget_fallback_filtered_queries'] == counters['unfiltered_queries'] ==
                    counters['roaring_checked_entries'] == 0, origin + ': unexpected mask fallback/path')
        if previous is not None:
            audit.check(counters['mask_queries'] == previous['mask_queries']+1, origin + ': mask query count delta')
            audit.check(counters['mask_checked_entries'] > previous['mask_checked_entries'], origin + ': mask not consumed')
            build_delta = counters['build_ns']-previous['build_ns']
        else:
            if starts_at_one:
                audit.check(counters['mask_queries'] == 1, origin + ': initial mask query count')
            build_delta = counters['build_ns'] if starts_at_one else 0
        audit.check(build_delta >= 0 and build_delta/1e6 <= row['stats']['total_ms']+1e-3,
                    origin + ': mask build not inside served native time')
        audit.check(counters['last_selected_frozen'] > 4096 and counters['mask_checked_entries'] > 0,
                    origin + ': mask eligibility/check count')
        previous = counters
    return {'enabled':enabled,'calls':len(rows),'all_calls_checked':True,'last':previous}


def verify_ingestion_hits(audit, config, truth, panel, rows, journal, origin):
    """Independent sparse reads, strict native frozen normalization, float64 dots.

    Live insertion normalization is double-accumulated and its rounded float32
    vector bytes have already been checked for ALL65536 rows by the journal
    audit. Frozen vectors use the pinned native float32 helper, not a substitute
    ideal cosine normalization. This never opens a native index or writes data.
    """
    library=C.CDLL(config['normalizer_library'])
    normalize=library.normalize_rows
    normalize.argtypes=[C.c_void_p,C.c_int,C.c_int,C.c_int];normalize.restype=C.c_int
    q=np.array(truth['queries'],dtype=np.float32,order='C',copy=True)
    audit.check(normalize(q.ctypes.data,*q.shape,1)==0 and np.array_equal(q,truth['normalized_queries']),
                origin+': exact query normalization helper differs from truth')
    paths={'base':Path(config['base']),
           'category':Path('/home/chatelet/fission-cascade-categories-113m-20261119/field-2.u32'),
           'dates':Path('/home/chatelet/fission-cascade-ranges-113m-20261122/published_at.i64'),
           'valid':Path('/home/chatelet/fission-cascade-ranges-113m-20261122/published_at.valid8')}
    def identity(fd):
        s=os.fstat(fd)
        return dict(device=s.st_dev,inode=s.st_ino,bytes=s.st_size,mtime_ns=s.st_mtime_ns,ctime_ns=s.st_ctime_ns)
    maximum=0.;hits=0;vectors={};metadata={}
    with ExitStack() as stack:
        fds={}
        for name,path in paths.items():
            fd=os.open(path,os.O_RDONLY);stack.callback(os.close,fd);fds[name]=fd
            audit.check(identity(fd)==journal['sources_before_and_after'][name], origin+': source identity '+name)
        for row in rows:
            ids,scores=row['ids'],row['scores'];ordinal=row['ordinal'];where=panel[ordinal]['where']
            audit.check(len(ids)==len(scores)==len(set(ids))==10,origin+': result cardinality/uniqueness')
            audit.check(all(math.isfinite(s) for s in scores) and all(a>=b for a,b in zip(scores,scores[1:])),origin+': finite ordered scores')
            for doc,score in zip(ids,scores):
                valid_id=type(doc) is int and 0<=doc<row['stats']['snapshot']['count']
                audit.check(valid_id,origin+': inadmissible ID range')
                if not valid_id:continue
                source=doc if doc<config['corpus_count'] else doc-config['corpus_count']
                if source not in metadata:
                    cat=struct.unpack('<I',os.pread(fds['category'],4,source*4))[0]
                    date=struct.unpack('<q',os.pread(fds['dates'],8,source*8))[0]
                    present=os.pread(fds['valid'],1,source)[0]
                    metadata[source]=(cat,date,present)
                cat,date,present=metadata[source]
                audit.check(present==1 and f'g{cat}'==where['bench_group2'] and
                            where['published_at']['gte']<=date<where['published_at']['lt'],origin+': metadata predicate')
                if doc not in vectors:
                    data=os.pread(fds['base'],config['dim']*2,8+source*config['dim']*2)
                    v=np.frombuffer(data,'<f2').astype(np.float32)
                    if doc<config['corpus_count']:
                        audit.check(normalize(v.ctypes.data,1,config['dim'],0)==0,origin+': invalid frozen source')
                    else:
                        high=v.astype(np.float64);v=(high/math.sqrt(float(high@high))).astype(np.float32)
                    vectors[doc]=v
                error=abs(float(score)-float(q[ordinal].astype(np.float64)@vectors[doc].astype(np.float64)))
                audit.check(math.isfinite(error) and error<2e-6,origin+': independently recomputed returned score')
                maximum=max(maximum,error);hits+=1
        for name,fd in fds.items():
            audit.check(identity(fd)==journal['sources_before_and_after'][name],origin+': source changed during sparse audit '+name)
    return {'returned_hits':hits,'unique_vectors':len(vectors),'maximum_score_error':maximum,
            'frozen_normalization':'pinned native normalize_rows(query=0), bit-exact query helper check',
            'live_normalization':'double-accumulated normalization rounded to float32; full journal bit identity required',
            'index_opened':False,'source_reads':'sparse read-only pread; no complete base scan'}


def verify_sources(audit, campaign):
    old=audit.read(GRAPH/'native/source-verification.json')
    new=audit.read(HERE/'native/source-verification.json')
    prototype=audit.read(PROTOTYPE/'prototype-verification.json')
    off=audit.read(PROTOTYPE/'macro-off-equivalence.json')
    if any(v is None for v in (old,new,prototype,off)):return None
    audit.check(sha(PROTOTYPE/'prototype-verification.json')==PROTOTYPE_SHA,'Pinned prototype proof changed')
    audit.check(prototype['status']=='pass' and off['byte_identical_with_mask_disabled'] is True and
                off['current_source_mask_disabled_sha256']==off['sealed_graph_binary_sha256']==GRAPH_SHA,
                'Mask-off binary identity proof')
    for key in ('macro-off-equivalence.json',):
        path=PROTOTYPE/key
        audit.check(sha(path)==prototype['proofs'][str(path.relative_to(HERE.parents[1]))]['sha256'],'Prototype supporting proof hash')
    manifests=[]
    for directory,build,expected in ((GRAPH,old,GRAPH_SHA),(HERE,new,MASK_SHA)):
        audit.check(build['library_sha256']==expected and sha(directory/'native/libfission-frozen-instrumented.so')==expected,
                    str(directory)+': actual binary hash')
        normalized={}
        for item in build['files']:
            path=(directory/'native/source'/item['path']).resolve()
            audit.check(path.is_relative_to((directory/'native/source').resolve()),'Source snapshot path escape')
            audit.check(path.stat().st_size==item['bytes'] and sha(path)==item['sha256'],'Sealed dependency changed: '+str(path))
            audit.proofs[str(path)]={'bytes':item['bytes'],'sha256':item['sha256']}
            normalized[str(path.relative_to((directory/'native/source').resolve()))]=item['sha256']
        manifests.append(normalized)
    audit.check(len(manifests[0])==26 and len(manifests[1])==27,'Native dependency counts')
    changed={key for key in set(manifests[0])|set(manifests[1]) if manifests[0].get(key)!=manifests[1].get(key)}
    audit.check(changed=={'src/anchor.c','src/anchor_residual_io.inc','experiments/frozen_filter_mask/engine.inc'},'Unexpected native source changes')
    for name in changed:
        audit.check(manifests[1][name]==prototype['sources'][name]['sha256'],'W4 source differs from exact-tested prototype: '+name)
    def normalized_command(build):
        cmd=list(build['command']);i=cmd.index('-o');cmd[i+1]='OUTPUT'
        return [v for v in cmd if v!='-DFISSIONDB_EXPERIMENTAL_FROZEN_FILTER_MASK']
    audit.check(normalized_command(old)==normalized_command(new),'Native compiler/options differ beyond mask macro')
    audit.check(new['command'].count('-DFISSIONDB_EXPERIMENTAL_FROZEN_FILTER_MASK')==1,'Mask macro missing/ambiguous')
    if campaign:
        for entry,expected in zip(campaign['runs'],(GRAPH_SHA,MASK_SHA)):
            audit.check(entry['native_library_sha256']==expected,entry['name']+': campaign native hash')
        for section in ('read_only_shared_source_hashes','python_binding_sources','runner_sources'):
            for name,digest in campaign[section].items():
                path=HERE/name if section=='runner_sources' else Path(name)
                if path.is_file():
                    audit.check(sha(path)==digest,'Frozen campaign source changed: '+str(path))
                    audit.proofs[str(path)]={'bytes':path.stat().st_size,'sha256':digest}
                else:audit.missing.append(str(path))
    return {'old_binary_sha256':GRAPH_SHA,'mask_binary_sha256':MASK_SHA,'mask_off_bit_identical':True,
            'changed_source_files':sorted(changed),'dependencies':[len(m) for m in manifests],
            'prototype_verification_sha256':PROTOTYPE_SHA}


def cross_run_comparison(results):
    """Describe matching logical snapshots; do not pretend live layouts match."""
    indexed=[]
    for result in results:
        groups=defaultdict(list)
        for row in result['_raw']:
            s=row['stats']['snapshot']
            groups[(row['ordinal'],s['count'],s['journal_bytes'],s['deleted_count'],s['filter_cardinality'])].append(row)
        indexed.append(groups)
    common=set(indexed[0])&set(indexed[1]);comparisons=[]
    for key in sorted(common):
        for a,b in zip(indexed[0][key],indexed[1][key]):
            comparisons.append({'ordinal':key[0],'snapshot_count':key[1],
                'sequence_graph':a['sequence'],'sequence_mask':b['sequence'],
                'ids_exact':a['ids']==b['ids'],
                'scores_float32_bits_exact':np.array_equal(np.asarray(a['scores'],'<f4').view('<u4'),np.asarray(b['scores'],'<f4').view('<u4'))})
    return {'matching_query_snapshot_keys':len(common),'paired_calls':len(comparisons),
            'distinct_queries_paired':len({r['ordinal'] for r in comparisons}),
            'all_paired_ids_exact':all(r['ids_exact'] for r in comparisons) if comparisons else None,
            'all_paired_scores_float32_bits_exact':all(r['scores_float32_bits_exact'] for r in comparisons) if comparisons else None,
            'comparisons':comparisons,'qualification':'descriptive only; independent runs may have different async Fission layouts. Strict equality is required by the separate same-overlay comparison.'}

def inspect_crud(audit, result):
    """Rebuild each mutation epoch independently; never open the tested index."""
    run=HERE/'runs/run2-graph-mask';directory=run/'mutations'
    for phase in ('mutations','recovery','ann-crud'):
        audit.phase(run,phase,expected_crash=phase=='mutations')
    paths={'initial':'initial.json','plan':'plan.json','ledger':'ledger.jsonl','ready':'ready.json',
           'expected':'expected-final.json','crash':'crash-controller.json','sentinels':'sentinels.jsonl',
           'concurrent_raw':'queries.jsonl','concurrent_checked':'query-audit.jsonl',
           'recovery':'recovery/report.json','recovery_raw':'recovery/queries.jsonl','recovery_checked':'recovery/audit.jsonl'}
    values={k:audit.read(directory/v,lines=v.endswith('.jsonl')) for k,v in paths.items()}
    for key,name in (('ann','report.json'),('ann_raw','queries.jsonl'),('ann_checked','audit.jsonl')):
        values[key]=audit.read(run/'ann-crud'/name,lines=name.endswith('.jsonl'))
    if any(v is None for v in values.values()) or result is None:return None
    ready,recovery,ann=values['ready'],values['recovery'],values['ann']
    for key in ('ready','recovery','ann','crash'):audit.memory(values[key],'run2-graph-mask/CRUD/'+key)
    audit.check(ready['status']=='ready_for_controller_sigkill' and ready['no_graceful_close'] is True,'CRUD ready state')
    audit.check(values['crash']['status']=='deliberate_crash_confirmed' and values['crash']['signal']==9,'CRUD intentional crash')
    audit.check(values['crash']['ready_sha256']==sha(directory/'ready.json')==recovery['worker_ready_sha256'],'CRUD crash/ready binding')
    audit.check(values['crash']['before']['InvocationID']==values['crash']['after']['InvocationID'],'CRUD crash invocation changed')
    audit.check(recovery['status']=='complete' and recovery['validation_queries']==64 and recovery['crud_targets']==24 and
                recovery['acknowledged_state_preserved'] is True and recovery['idempotency_receipts_preserved'] is True,'CRUD recovery')
    audit.check(sha(directory/'ledger.jsonl')==ready['ledger_sha256']==ann['ledger_sha256'],'CRUD ledger binding')
    audit.check(sha(directory/'queries.jsonl')==ready['raw_queries_sha256'],'CRUD concurrent raw binding')
    audit.check(ann['status']=='pass' and ann['completed_targets']==24 and ann['all_snapshots_broad_ann'] is True and
                ann['all_returned_ids_and_scores_verified'] is True and ann['journal_unchanged'] is True,'CRUD ANN result')
    audit.check(ann['raw_queries_sha256']==sha(run/'ann-crud/queries.jsonl') and
                ann['audit_sha256']==sha(run/'ann-crud/audit.jsonl') and
                ann['recovery_report_sha256']==sha(directory/'recovery/report.json'),'CRUD ANN report bindings')
    audit.check(ann['top_k']==100 and ann['frozen_choice']=={'nprobe':12288,'rerank':400,'threads':1,'memory_bytes':1_000_000_000},'CRUD fixed query profile')
    config=result['config'];base=config['corpus_count'];initial=values['initial'];ledger=values['ledger']
    audit.check(initial['allocated_count']==base+65536 and initial['deleted_count']==0,'CRUD initial state')
    audit.check(len(values['plan']['base_targets'])==len(values['plan']['live_targets'])==8 and values['plan']['new_insertions']==8,'CRUD target plan')
    audit.check(len(ledger)==ready['mutations']==ready['sentinels']==len(values['sentinels']),'CRUD sentinel/mutation coverage')
    for i,(record,sentinel) in enumerate(zip(ledger,values['sentinels']),1):
        audit.check(record['sequence']==sentinel['sequence']==i and record['doc_id']==sentinel['doc_id'] and record['operation']==sentinel['operation'],'CRUD ledger/sentinel sequence')
    with np.load(config['truth'],allow_pickle=False) as data:truth={k:data[k] for k in data.files}
    with np.load(run/'live-oracle.npz',allow_pickle=False) as data:live={k:data[k] for k in data.files}
    cases=authenticate_cases(audit,config['cases'])['cases'][0]['queries']
    normal=C.CDLL(config['normalizer_library']).normalize_rows
    normal.argtypes=[C.c_void_p,C.c_int,C.c_int,C.c_int];normal.restype=C.c_int
    cache={};metadata_cache={};vector_files={};snapshots=[initial];states=[{}];maximum_error=0.;hits=0
    def matches(meta,ordinal):
        where=cases[ordinal]['where']
        return meta is not None and meta.get('bench_group2')==where['bench_group2'] and meta.get('published_at') is not None and where['published_at']['gte']<=meta['published_at']<where['published_at']['lt']
    with ExitStack() as stack:
        paths={'base':Path(config['base']),
          'category':Path('/home/chatelet/fission-cascade-categories-113m-20261119/field-2.u32'),
          'date':Path('/home/chatelet/fission-cascade-ranges-113m-20261122/published_at.i64'),
          'valid':Path('/home/chatelet/fission-cascade-ranges-113m-20261122/published_at.valid8')}
        fds={}
        for name,path in paths.items():
            fd=os.open(path,os.O_RDONLY);stack.callback(os.close,fd);fds[name]=fd
        def source_vector(source):return np.frombuffer(os.pread(fds['base'],2048,8+source*2048),'<f2').astype(np.float32)
        def original(doc):
            if doc>=initial['allocated_count']:return None
            source=doc if doc<base else doc-base
            if source not in metadata_cache:
                cat=struct.unpack('<I',os.pread(fds['category'],4,source*4))[0]
                date=struct.unpack('<q',os.pread(fds['date'],8,source*8))[0]
                meta={'bench_group2':f'g{cat}'}
                if os.pread(fds['valid'],1,source)==b'\1':meta['published_at']=date
                metadata_cache[source]=meta
            return metadata_cache[source],('initial',doc)
        def current(doc,epoch):return states[epoch].get(doc,original(doc))
        def vector(version):
            key=version[1]
            if key not in cache:
                if key[0]=='initial':
                    doc=key[1];v=source_vector(doc if doc<base else doc-base)
                    if doc<base:
                        audit.check(normal(v.ctypes.data,1,1024,0)==0,'CRUD frozen normalization')
                    else:
                        high=v.astype(np.float64);v=(high/math.sqrt(float(high@high))).astype(np.float32)
                else:v=vector_files[key[1]]
                cache[key]=v
            return cache[key]
        allocated=initial['allocated_count'];deleted=0
        for i,record in enumerate(ledger,1):
            doc=record['doc_id'];op=record['operation'];prior=current(doc,i-1);next_state=dict(states[-1])
            audit.check(op in ('insert','update','metadata','delete') and record['start_ns']<record['ack_ns'] and
                        (i==1 or record['start_ns']>=ledger[i-2]['ack_ns']),'CRUD event order')
            if op=='insert':audit.check(doc==allocated and prior is None,'CRUD insertion ID');allocated+=1
            elif op!='delete':audit.check(prior is not None,'CRUD resurrection')
            if op=='delete':
                deleted+=int(prior is not None);next_state[doc]=None
            else:
                p=(directory/record['vector']['file']).resolve()
                audit.check(p.is_relative_to(directory.resolve()) and sha(p)==record['vector']['sha256'],'CRUD captured vector binding')
                audit.proofs[str(p)]={'bytes':p.stat().st_size,'sha256':sha(p)}
                v=np.load(p,allow_pickle=False);audit.check(v.shape==(1024,) and v.dtype==np.float32 and np.isfinite(v).all(),'CRUD vector format')
                vector_files[record['vector']['file']]=v
                if op=='metadata':
                    audit.check(np.array_equal(v,vector(prior)),'CRUD metadata changed vector')
                else:
                    source=source_vector(record['source_id']);high=source.astype(np.float64)
                    expected=(high/math.sqrt(float(high@high))).astype(np.float32)
                    audit.check(hashlib.sha256(source.tobytes()).hexdigest()==record['input_vector_sha256'] and np.array_equal(v,expected),'CRUD replacement normalized vector differs')
                next_state[doc]=(record['metadata'],('capture',record['vector']['file']))
            audit.check(record['snapshot']['allocated_count']==allocated and record['snapshot']['deleted_count']==deleted and
                        record['snapshot']['journal_bytes']>=snapshots[-1]['journal_bytes'],'CRUD logical transition')
            states.append(next_state);snapshots.append(record['snapshot'])
        audit.check(len(states[-1])==24,'CRUD distinct targets')
        for key in ('allocated_count','deleted_count','journal_bytes','idempotency_records'):
            audit.check(snapshots[-1][key]==values['expected']['index'][key]==recovery['index'][key]==ann['logical_counters_unchanged'][key],'CRUD recovered logical counter '+key)
        for doc,version in states[-1].items():
            audit.check(values['expected']['documents'][str(doc)]['state']==(None if version is None else version[0]),'CRUD final metadata/tombstone')
        def check_hits(row,epoch,q,ordinal):
            nonlocal maximum_error,hits
            snap=row['stats']['snapshot'];state=snapshots[epoch]
            audit.check(snap['count']==state['allocated_count'] and snap['journal_bytes']==state['journal_bytes'] and snap['deleted_count']==state['deleted_count'],'CRUD query logical snapshot')
            cardinality=int(truth['eligible_counts'][0,ordinal])+int(live['eligible'][ordinal].sum())
            for doc,version in states[epoch].items():
                previous=original(doc)
                cardinality+=int(matches(None if version is None else version[0],ordinal))-int(matches(None if previous is None else previous[0],ordinal))
            audit.check(snap['filter_cardinality']==cardinality>4096,'CRUD independent predicate cardinality')
            audit.check(len(row['ids'])==len(row['scores'])==len(set(row['ids'])),'CRUD hit shape')
            audit.check(row['stats']['probes']==12288,'CRUD query probes')
            for doc,score in zip(row['ids'],row['scores']):
                version=current(doc,epoch)
                audit.check(0<=doc<state['allocated_count'] and version is not None and matches(None if version is None else version[0],ordinal),'CRUD stale/deleted/wrong-filter hit')
                if version is not None:
                    error=abs(float(score)-float(q.astype(np.float64)@vector(version).astype(np.float64)))
                    maximum_error=max(maximum_error,error);hits+=1
                    audit.check(math.isfinite(error) and error<=3e-6,'CRUD independently recomputed vector score')
            return cardinality
        for label in ('concurrent','recovery'):
            raw,checked=values[label+'_raw'],values[label+'_checked']
            audit.check(len(raw)==len(checked) and len(raw)>=64,'CRUD query coverage '+label)
            if label=='recovery':audit.check([r['ordinal'] for r in raw]==np.flatnonzero(truth['splits']=='validation').tolist(),'CRUD recovery panel')
            verify_mask_sequence(audit,raw,True,'CRUD/'+label)
            for row,proof in zip(raw,checked):
                ordinal=row['ordinal'];epoch=proof['epoch'];q=truth['normalized_queries'][ordinal]
                lower=sum(r['ack_ns']<=row['start_ns'] for r in ledger);upper=sum(r['start_ns']<=row['end_ns'] for r in ledger)
                audit.check(lower<=epoch<=upper and 0<=epoch<=len(ledger),'CRUD temporally impossible epoch')
                audit.check(row['query_id']==proof['query_id']==cases[ordinal]['query_id'] and row['predicate']==cases[ordinal]['id'],'CRUD panel identity')
                cardinality=check_hits(row,epoch,q,ordinal)
                changed=set(states[epoch]);merged=[];survivors=0
                for doc,score in zip(truth['ids'][0,ordinal],truth['scores'][0,ordinal]):
                    if int(doc) not in changed:merged.append((float(score),int(doc)));survivors+=1
                audit.check(survivors>=10,'CRUD frozen top100 coverage exhausted')
                for j,doc in enumerate(live['ids']):
                    if live['eligible'][ordinal,j] and int(doc) not in changed:merged.append((float(live['scores'][ordinal,j]),int(doc)))
                for doc,version in states[epoch].items():
                    if version is not None and matches(version[0],ordinal):merged.append((float(q.astype(np.float64)@vector(version).astype(np.float64)),doc))
                merged.sort(key=lambda hit:(-hit[0],hit[1]));exact=[doc for _,doc in merged[:10]]
                audit.check(exact==proof['oracle']['ids'] and cardinality==proof['oracle']['eligible_count'] and
                            len(set(row['ids'])&set(exact))/10==proof['recall10'] and proof['membership_scores_and_snapshot_verified'] is True,'CRUD independent oracle merge')
        audit.check(len(values['ann_raw'])==len(values['ann_checked'])==24 and
                    {r['target_id'] for r in values['ann_raw']}==set(states[-1]),'CRUD ANN target coverage')
        verify_mask_sequence(audit,values['ann_raw'],True,'CRUD/ANN')
        outcomes=defaultdict(int)
        for row,proof in zip(values['ann_raw'],values['ann_checked']):
            doc=row['target_id'];version=current(doc,len(ledger));represented=version
            if represented is None:
                represented=next(current(doc,e) for e in range(len(ledger)-1,-1,-1) if current(doc,e) is not None)
            q=np.array(vector(represented),dtype=np.float32,copy=True)
            audit.check(hashlib.sha256(q.tobytes()).hexdigest()==row['query_vector_sha256'],'CRUD self query vector binding')
            audit.check(normal(q.ctypes.data,1,1024,1)==0,'CRUD self query normalization')
            ordinal=row['predicate_ordinal'];cardinality=check_hits(row,len(ledger),q,ordinal)
            audit.check(row['target_id']==proof['target_id'] and row['top_k']==100 and row['nprobe']==12288 and row['rerank']==400 and
                        row['allowed_ids_used'] is row['diagnostic_ids_used'] is False,'CRUD broad ANN query constraints')
            audit.check(row['where']==cases[ordinal]['where'] and proof['audit']['errors']==[] and
                        proof['audit']['filter_cardinality']==proof['audit']['expected_filter_cardinality']==cardinality,'CRUD ANN audit flags')
            expected_outcome='found' if version is not None else 'deleted_absent'
            audit.check(proof['target']['outcome']==expected_outcome and (doc in row['ids'])==(version is not None),'CRUD target visibility')
            outcomes[expected_outcome]+=1
        audit.check(outcomes['found']==ann['outcomes']['found'] and outcomes['deleted_absent']==ann['outcomes']['deleted_absent'],'CRUD outcome summary')
    return {'status':'pass' if not audit.failures else 'fail','targets':24,'events':len(ledger),
            'concurrent_queries':len(values['concurrent_raw']),'recovery_queries':len(values['recovery_raw']),
            'ann_queries':24,'returned_hits_recomputed':hits,'maximum_score_error':maximum_error,
            'outcomes':dict(outcomes),'intentional_sigkill_verified':True,'index_opened_by_auditor':False}

def verify_dependencies(audit):
    ready=audit.read(HERE/'dependencies-ready.json')
    if ready is None:return None
    audit.check(ready['status']=='prior_2gb_campaign_and_optional_diagnostic_complete','Prior campaign dependency state')
    audit.check(len(ready['services'])==2,'Prior controller dependency count')
    for service in ready['services']:
        p=service['properties'];audit.check(p['MainPID']=='0' and p['SubState']!='running' and p['Result']=='success' and p['ExecMainStatus']=='0','Previous heavy controller active/failed')
    for item in ready['proofs']:
        value=audit.read(item['path'])
        if value is not None:
            audit.check(sha(item['path'])==item['sha256'] and value['properties']['Result']=='success' and value['properties']['ExecMainStatus']=='0','Previous terminal phase proof')
    return {'status':ready['status'],'previous_phase_proofs':len(ready['proofs']),'services':ready['services']}


def run(require_crud=False, require_same_snapshot=False):
    audit=Audit();campaign=audit.read(HERE/'campaign.json');protocol=audit.read(HERE/'protocol.json')
    amendment=audit.read(HERE/'snapshot-temporal-audit-amendment-20261206.json')
    if amendment is not None:audit.check(amendment['status']=='pass','Snapshot/ACK amendment tests failed')
    profile=audit.read(GRAPH/'routing-choice.json');results=[];source_integrity=None;dependencies=None;crud=None;same=None
    try:source_integrity=verify_sources(audit,campaign)
    except Exception as error:audit.failures.append('Source verification exception: '+repr(error))
    try:dependencies=verify_dependencies(audit)
    except Exception as error:audit.failures.append('Dependency verification exception: '+repr(error))
    if campaign:
        audit.check([r['mode'] for r in campaign['runs']]==ORDER and
                    [r['name'] for r in campaign['runs']]==['run1-graph-only','run2-graph-mask'],'Two-run order')
        audit.check(campaign['per_run_insertions']==65536 and campaign['total_insertions']==131072 and campaign['memory_max']==4_000_000_000,'Campaign fixed counts/memory')
        if profile:audit.check(profile['chosen_ef']==campaign['profile_ef']==128 and profile['library_sha256']==GRAPH_SHA,'Previously frozen graph profile')
        if protocol:
            p=protocol['plan'];audit.check(p['runs']==ORDER and p['memory_max']==4_000_000_000 and p['memory_swap_max']==0 and
                p['query_nprobe']==12288 and p['query_rerank']==400 and p['query_memory_budget']==1_000_000_000 and
                p['insertions_each']==65536 and p['graph_ef']==128 and p['unpaced'] is True,'Protocol values')
        for entry in campaign['runs']:
            try:
                value=inspect_run(audit,campaign,entry)
                if value is not None:results.append(value)
            except Exception as error:audit.failures.append(entry['name']+': audit exception '+repr(error))
    if require_crud:
        try:crud=inspect_crud(audit,next((r for r in results if r['mode']=='graph-mask'),None))
        except Exception as error:audit.failures.append('CRUD independent audit exception: '+repr(error))
    if require_same_snapshot:
        try:same=inspect_same_snapshot(audit)
        except Exception as error:audit.failures.append('Same-snapshot audit exception: '+repr(error))
    summaries={};cross=None
    if len(results)==2:
        keys=('corpus_count','dim','index','base','residual','ordered_fields','cell_capacity','max_cells','memory_max',
              'memory_swap_max','search_cpus','query_context_memory_bytes','truth','cases','metadata_sha256','normalizer_library','routing')
        audit.check(all(results[0]['config'][k]==results[1]['config'][k] for k in keys),'Cross-mode frozen configuration differs')
        audit.check(results[0]['source_identities']==results[1]['source_identities'],'Cross-mode immutable source identity differs')
        audit.check(results[0]['content_proofs']==results[1]['content_proofs'],'Cross-mode stored vectors/metadata/receipts differ')
        audit.check(results[0]['config']['live']!=results[1]['config']['live'],'Overlays are not private and distinct')
        cross=cross_run_comparison(results)
        for r in results:
            memory=[m for m in audit.memories if m['origin'].startswith(r['name']+'/ingestion/report.json')]
            concurrent=r['query_groups']['starts_during_writer']
            target=(concurrent['complete_64_query_panel'] and concurrent['latency'] is not None and
                    concurrent['latency']['p95_ms']<400 and concurrent['equal_query_mean_recall10']>=.98 and
                    r['ack_plus_drain_vectors_per_second']>1000)
            summaries[r['mode']]={'runs':[r['name']],'inserted':r['inserted'],
              'ack_vectors_per_second':r['ack_vectors_per_second'],'ack_plus_drain_vectors_per_second':r['ack_plus_drain_vectors_per_second'],
              'including_graph_preparation_vectors_per_second':r['inserted']/(r['ack_plus_drain_seconds']+r['preparation_seconds']),
              'sum_ack_seconds':r['ack_seconds'],'sum_ack_plus_drain_seconds':r['ack_plus_drain_seconds'],
              'sum_graph_preparation_seconds':r['preparation_seconds'],
              'rss_peak_bytes':max((m['rss_peak_bytes'] for m in memory),default=None),
              'cgroup_peak_bytes':max((m['memory.peak'] for m in memory),default=None),
              'query_groups':r['query_groups'],'joint_1000vps_400ms_98pct_target_met':target,
              'joint_target_requires_full_64_concurrent_query_panel':True}
        summaries['graph_mask_over_graph_only']={key:summaries['graph-mask'][key]/summaries['graph-only'][key] for key in
            ('ack_vectors_per_second','ack_plus_drain_vectors_per_second','including_graph_preparation_vectors_per_second')}
    for r in results:r.pop('_rows',None);r.pop('_raw',None)
    status='fail' if audit.failures else 'incomplete' if audit.missing or len(results)!=2 or (require_crud and crud is None) or (require_same_snapshot and same is None) else 'pass'
    return {'status':status,'created_utc':datetime.now(timezone.utc).isoformat(),
      'scope':'Independent4GB graph-only/graph-mask comparison, one pass each; full journal evidence, independently merged snapshot truth and sparse normalized score checks, CRUD epochs and same-overlay equality.',
      'crud_required':require_crud,'same_snapshot_required':require_same_snapshot,'missing':audit.missing,'failures':audit.failures,
      'source_integrity':source_integrity,'dependencies':dependencies,'crud':crud,'same_snapshot':same,
      'routing_pair_agreement_criterion_met':profile.get('criterion_met') if profile else None,
      'panel_authentication':{k:{n:v for n,v in value.items() if n!='cases'} for k,value in audit.panels.items()},
      'launch_cases_hash_omissions':audit.launch_case_hash_omissions,'runs':results,'aggregate':summaries,
      'cross_run_comparison':cross,'memory_observations':audit.memories,
      'definitions':{'primary_concurrent':'Query starts in [producer.started,last_ack), from raw monotonic timestamps.',
        'overlap':'Query interval intersects [producer.started,last_ack).',
        'tail':'Starts at/after last ACK; may overlap immediate split drain.',
        'recall':'Both call-weighted and equal-query64 macro averages are reported with observed panel coverage.',
        'memory':'Kernel in-process cgroup peak includes file cache/opening/graph build; new4GB cap is distinct from previous2GB campaign.',
        'timing':'Mask build is inside served latency; stats collection is outside it. Opening, graph building, exact references and pre-phase eviction are separate.',
        'limitations':'Exploratory one pass per4GBmode, no repetition CI, no 1B qualification. Cross-run matching logical snapshots can have different async Fission layouts; strict equivalence uses one final overlay.'},
      'proofs':audit.proofs,'auditor_sha256':sha(__file__)}


def inspect_same_snapshot(audit):
    root=HERE/'same-snapshot';report=audit.read(root/'report.json')
    prerequisite=audit.read(root/'prerequisite.json');children={};raws={}
    for mode in ('unmasked','masked'):
        children[mode]=audit.read(root/mode/'report.json')
        raws[mode]=audit.read(root/mode/'queries.jsonl',lines=True)
        launch=audit.read(root/f'launch-{mode}.json');started=audit.read(root/f'started-{mode}.json');final=audit.read(root/f'final-{mode}.json')
        if all(v is not None for v in (launch,started,final)):
            a,b=started['properties'],final['properties']
            audit.check(launch['unit']==started['unit']==final['unit'] and a['InvocationID']==b['InvocationID'], 'Same-snapshot unit identity '+mode)
            audit.check(b['MainPID']=='0' and b['SubState']!='running' and b['Result']=='success' and b['ExecMainStatus']=='0','Same-snapshot terminal state '+mode)
            audit.check(4_000_000_000-4096<int(b['MemoryMax'])<=4_000_000_000 and b['MemorySwapMax']=='0' and
                        b['AllowedCPUs'] in ('5 6','5-6') and b['CPUAffinity'] in ('5 6','5-6'),'Same-snapshot resources '+mode)
            for path,digest in launch['sources'].items():
                audit.check(sha(path)==digest,'Same-snapshot launch source changed: '+path)
                audit.proofs[path]={'bytes':Path(path).stat().st_size,'sha256':digest}
    if report is None or prerequisite is None or any(v is None for v in [*children.values(),*raws.values()]):return None
    audit.check(report['status']=='pass' and report['queries']==88 and report['validation_queries']==64 and report['crud_self_queries']==24,'Same-snapshot result/counts')
    for field in ('identical_ordered_ids_and_float32_score_bits','identical_query_inputs_snapshots_and_scan_counts',
                  'all_88_queries_used_mask_without_fallback','journal_unchanged_across_both_children'):
        audit.check(report[field] is True,'Same-snapshot flag '+field)
    audit.check(report['differences']==[] and report['graph_builds']==report['explicit_mutations']==0 and
                report['served_latency_claim'] is report['recall_claim'] is report['one_billion_qualification'] is False,'Same-snapshot diagnostic scope')
    audit.check(prerequisite['launch_sha256']==sha(HERE/'controller-launch.json') and prerequisite['properties']['Result']=='success' and
                prerequisite['properties']['MainPID']=='0','Same-snapshot prior main controller')
    config=audit.read(HERE/'runs/run2-graph-mask/config.json')
    ann=audit.read(HERE/'runs/run2-graph-mask/ann-crud/report.json')
    ann_raw=audit.read(HERE/'runs/run2-graph-mask/ann-crud/queries.jsonl',lines=True)
    if any(v is None for v in (config,ann,ann_raw)):return None
    cases=authenticate_cases(audit,config['cases'])
    if cases is None:return None
    panel=cases['cases'][0]['queries']
    with np.load(config['truth'],allow_pickle=False) as data:
        queries=data['queries'];selected=np.flatnonzero(data['splits']=='validation').tolist()
    audit.check(report['journal_sha256']==ann['journal_sha256']==sha(Path(config['live'])/'live.log'),'Same-snapshot authoritative journal hash')
    audit.check(report['logical_counters']==ann['logical_counters_unchanged'],'Same-snapshot logical state binding')
    comparison_keys=('sequence','kind','ordinal','query_id','target_id','predicate_ordinal','where','top_k','vector_revision',
                     'purpose','query_vector_sha256','ids','score_float32_bits','snapshot','entries','bytes','probes')
    for mode,expected_sha in (('unmasked',GRAPH_SHA),('masked',MASK_SHA)):
        child=children[mode];rows=raws[mode]
        audit.memory(child,'same-snapshot/'+mode)
        audit.check(report['child_reports'][mode]['sha256']==sha(root/mode/'report.json') and child['status']=='pass' and
                    child['native_library_sha256']==expected_sha,'Same-snapshot child report binding '+mode)
        audit.check(report['child_reports'][mode]['memory']==child['memory'] and
                    report['child_reports'][mode]['native_library_sha256']==expected_sha,'Same-snapshot child summary '+mode)
        audit.check(child['raw_sha256']==sha(root/mode/'queries.jsonl') and len(rows)==88,'Same-snapshot raw binding '+mode)
        audit.check(child['logical_counters_before']==child['logical_counters_after']==report['logical_counters'] and
                    child['journal_sha256_before']==child['journal_sha256_after']==report['journal_sha256'],'Same-snapshot state changed '+mode)
        audit.check(child['routing_before']==child['routing_after'] and child['routing_after']['build_calls']==child['routing_after']['rows']==child['graph_builds']==0,'Same-snapshot graph/writes '+mode)
        for path,digest in child['source_hashes_before_and_after'].items():
            audit.check(sha(path)==digest,'Same-snapshot query input changed: '+path)
            audit.proofs[path]={'bytes':Path(path).stat().st_size,'sha256':digest}
        previous=None
        for i,row in enumerate(rows):
            audit.check(row['sequence']==i and row['probes']==12288,'Same-snapshot sequence/probes')
            audit.check(len(row['ids'])==len(row['scores'])==len(set(row['ids']))==row['top_k'] and
                        all(math.isfinite(v) for v in row['scores']) and all(a>=b for a,b in zip(row['scores'],row['scores'][1:])),
                        'Same-snapshot result shape/scores')
            audit.check(np.asarray(row['scores'],'<f4').view('<u4').tolist()==row['score_float32_bits'],'Same-snapshot score bits inconsistent with scores')
            snap=row['snapshot'];logical=report['logical_counters']
            audit.check(snap['count']==logical['allocated_count'] and snap['journal_bytes']==logical['journal_bytes'] and
                        snap['deleted_count']==logical['deleted_count'] and snap['filter_cardinality']>4096,'Same-snapshot query logical state')
            if i<64:
                ordinal=selected[i]
                digest=hashlib.sha256(np.ascontiguousarray(queries[ordinal],dtype=np.float32).tobytes()).hexdigest()
                audit.check(row['kind']=='validation' and row['ordinal']==ordinal and row['where']==panel[ordinal]['where'] and
                            row['query_id']==panel[ordinal]['query_id'] and row['top_k']==10 and row['query_vector_sha256']==digest,'Same-snapshot validation input')
            else:
                source=ann_raw[i-64]
                audit.check(row['kind']=='crud_self' and row['top_k']==100 and all(row.get(k)==source.get(k) for k in
                    ('target_id','predicate_ordinal','where','vector_revision','purpose','query_vector_sha256')),'Same-snapshot CRUD self input')
            counters=row['frozen_filter_mask_stats']
            if mode=='unmasked':audit.check(counters is None,'Same-snapshot baseline mask unexpectedly active')
            else:
                audit.check(counters['owned_bytes']==counters['required_bytes']==14_190_096 and counters['mask_queries']==i+1 and
                    counters['budget_fallback_filtered_queries']==counters['unfiltered_queries']==counters['roaring_checked_entries']==0 and
                    counters['last_selected_frozen']>4096,'Same-snapshot mask allocation/path')
                audit.check(counters['mask_checked_entries']>(previous['mask_checked_entries'] if previous else 0) and
                    counters['build_ns']>=(previous['build_ns'] if previous else 0),'Same-snapshot mask counters')
                previous=counters
        audit.check(child['mask_stats_final']==rows[-1]['frozen_filter_mask_stats'],'Same-snapshot final mask evidence')
    for a,b in zip(raws['unmasked'],raws['masked']):
        audit.check(all(a.get(k)==b.get(k) for k in comparison_keys),'Same-snapshot strict ID/score/input/snapshot/scan mismatch '+str(a['sequence']))
    audit.check(children['unmasked']['source_hashes_before_and_after']==children['masked']['source_hashes_before_and_after'],'Same-snapshot child input manifests differ')
    audit.check(report['mask_stats_final']==children['masked']['mask_stats_final'],'Same-snapshot aggregate mask counters')
    return report


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--require-crud',action='store_true')
    parser.add_argument('--require-same-snapshot',action='store_true');parser.add_argument('--output',type=Path)
    args=parser.parse_args();result=run(args.require_crud,args.require_same_snapshot)
    encoded=json.dumps(result,indent=2,allow_nan=False)+'\n'
    if args.output:
        with args.output.open('x') as out:out.write(encoded)
    print(encoded,end='')
    raise SystemExit(0 if result['status']=='pass' else 2 if result['status']=='incomplete' else 1)
