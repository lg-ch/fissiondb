"""Independent read-only ABBA aggregation. Does not launch/repeat measurements.

Run only after the four ingestion/oracle/journal audits have finished. Missing
evidence produces an explicit incomplete result; failed checks produce failure.
The optional --require-crud also requires the graph run's crash/CRUD evidence.
"""
import argparse
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import statistics

import numpy as np

HERE = Path(__file__).resolve().parent
ORDER = ['baseline', 'graph', 'graph', 'baseline']
PRIOR_MANIFEST_SHA256 = 'a1bde5e6e7d857c3b957e5c6e152ec18100c26c21edd5118ae67c706c153580a'


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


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
                    self.check(0 < item['memory.max'] <= 2_000_000_000, origin + ': memory limit')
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
        if started and final:
            a, b = started['properties'], final['properties']
            self.check(a['InvocationID'] == b['InvocationID'], str(run) + ': invocation changed ' + phase)
            self.check(b['MainPID'] == '0' and b['SubState'] != 'running', str(run) + ': phase active ' + phase)
            self.check(b['Result'] == ('signal' if expected_crash else 'success') and
                       b['ExecMainStatus'] == ('9' if expected_crash else '0'), str(run) + ': exit ' + phase)
            self.check(int(b['MemoryMax']) <= 2_000_000_000 and b['MemorySwapMax'] == '0', str(run) + ': unit memory ' + phase)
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
    shared = audit.read(HERE / 'shared-inputs-identity.json')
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
        'limitation': 'Launch manifests omitted the cases hash. The supplementary capture was made during the first baseline, not before that run. Authentication uses the previously published panel hash and unchanged inode/mtime/ctime, plus the supplementary capture and current bytes; this is not an initial per-launch hash.'}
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
    audit.check(config['native_library_sha256'] == campaign['native_library_sha256'], entry['name'] + ': library config')
    audit.check(config['routing']['ef'] == (campaign['profile_ef'] if entry['mode'] == 'graph' else 0), entry['name'] + ': routing EF')
    audit.check(config['routing']['degree'] == 32 and config['routing']['build_ef'] == 192, entry['name'] + ': graph profile')
    for launch in launches:
        fingerprints = {p['path']: p['sha256'] for p in launch['sources']}
        audit.check(fingerprints.get(config['native_library']) == campaign['native_library_sha256'], entry['name'] + ': launch library mismatch')
        audit.check(fingerprints.get(str(run / 'config.json')) == entry['config_sha256'], entry['name'] + ': launch config mismatch')
        if config['cases'] in fingerprints:
            audit.check(fingerprints[config['cases']] == sha(config['cases']), entry['name'] + ': launch filter cases mismatch')
        else:
            audit.launch_case_hash_omissions.append({'unit': launch['unit'], 'run': entry['name'],
                'cases': config['cases'], 'authentication': 'Prior published panel + supplementary capture + unchanged source identity; no per-launch cases hash recorded.'})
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
    audit.check(delta['graph_rows'] == (n if entry['mode'] == 'graph' else 0), entry['name'] + ': routing used')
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
            merged = list(zip(t['scores'][0, ordinal].astype(float), t['ids'][0, ordinal].astype(int)))
            merged.extend(zip(l['scores'][ordinal, included].astype(float), l['ids'][included].astype(int)))
            merged.sort(key=lambda hit: (-hit[0], hit[1])); exact = [int(doc) for _, doc in merged[:10]]
            recall = len(set(row['ids']) & set(exact)) / 10
            audit.check(exact == proof['oracle_ids'] and recall == proof['recall10'], entry['name'] + ': independent recall ' + str(i))
            audit.check(row['start_monotonic'] < row['end_monotonic'] and math.isfinite(row['total_ms']) and row['total_ms'] > 0,
                        entry['name'] + ': query timestamps ' + str(i))
            audited_rows.append(dict(ordinal=ordinal, recall10=recall, total_ms=row['total_ms'],
                start=row['start_monotonic'], end=row['end_monotonic'], legacy_flag=row['writer_active_at_start']))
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
            'stage_seconds': seconds, 'stage_share_of_instrumented': {k: v / instrumented for k, v in seconds.items()},
            'stage_share_of_ack_wall': {k: v / elapsed for k, v in seconds.items()},
            'native_timed_fraction_of_batch_ack_sum': instrumented / (sum(b['ack_ms'] for b in batches) / 1000),
            'snapshot_temporal_checks': {'queries':len(raw), 'rule':'ACKs before start <= snapshot prefix <= batches started before end; journal offset bound to same prefix'},
            'query_groups': {key: recall_summary(rows) for key, rows in groups.items()}, '_rows': groups}


def run(require_crud=False):
    audit = Audit()
    amendment = audit.read(HERE / 'snapshot-temporal-audit-amendment-20261206.json')
    if amendment is not None:
        audit.check(amendment['status'] == 'pass', 'Snapshot/ACK amendment tests failed')
    campaign = audit.read(HERE / 'campaign.json')
    protocol = audit.read(HERE / 'protocol.json')
    preflight = audit.read(HERE / 'routing-preflight.json')
    results = []
    if campaign:
        audit.check([r['mode'] for r in campaign['runs']] == ORDER, 'ABBA order')
        for entry in campaign['runs']:
            try:
                result = inspect_run(audit, campaign, entry)
                if result:
                    results.append(result)
            except Exception as error:
                audit.failures.append(entry['name'] + ': audit exception ' + repr(error))
    if preflight:
        audit.memory(preflight, 'routing-preflight.json')
        audit.check(preflight['status'] == 'complete', 'Routing preflight incomplete')
        if campaign:
            audit.check(preflight['chosen_ef'] == campaign['profile_ef'] and
                        preflight['library_sha256'] == campaign['native_library_sha256'], 'Preflight profile/library mismatch')
            audit.check(sha(campaign['profile_evidence']['path']) == campaign['profile_evidence']['sha256'], 'Profile evidence changed')
        if protocol:
            audit.check(preflight['protocol_sha256'] == sha(HERE / 'protocol.json'), 'Preflight protocol changed')
    if require_crud:
        run_path = HERE / 'runs' / 'run3-graph'
        for phase in ('mutations', 'recovery', 'ann-crud'):
            audit.phase(run_path, phase, expected_crash=phase == 'mutations')
        for relative, expected in (('mutations/ready.json', 'ready_for_controller_sigkill'),
                ('mutations/recovery/report.json', 'complete'), ('ann-crud/report.json', 'pass')):
            value = audit.read(run_path / relative)
            if value:
                audit.check(value['status'] == expected, 'CRUD status ' + relative)
                audit.memory(value, 'run3-graph/' + relative)
        audit.read(run_path / 'mutations/crash-controller.json')
    summaries = {}
    if len(results) == 4:
        keys = ('corpus_count', 'dim', 'index', 'base', 'residual', 'ordered_fields', 'cell_capacity', 'max_cells',
                'memory_max', 'memory_swap_max', 'search_cpus', 'truth', 'cases', 'metadata_sha256', 'normalizer_library', 'native_library_sha256')
        for result in results[1:]:
            audit.check(all(result['config'][k] == results[0]['config'][k] for k in keys), result['name'] + ': immutable/query configuration differs')
            audit.check(result['source_identities'] == results[0]['source_identities'], result['name'] + ': source identities differ')
            audit.check(result['content_proofs'] == results[0]['content_proofs'], result['name'] + ': stored vectors/metadata/receipts differ')
        audit.check(len({r['config']['live'] for r in results}) == 4, 'Private overlays must be distinct')
        for mode in ('baseline', 'graph'):
            selected = [r for r in results if r['mode'] == mode]
            total = sum(r['inserted'] for r in selected)
            ack = sum(r['ack_seconds'] for r in selected); drained = sum(r['ack_plus_drain_seconds'] for r in selected)
            prep = sum(r['preparation_seconds'] for r in selected)
            memory = [m for m in audit.memories if any(m['origin'].startswith(r['name'] + '/ingestion/report.json') for r in selected)]
            summaries[mode] = {'runs': [r['name'] for r in selected], 'inserted': total,
                'ack_vectors_per_second': total / ack, 'ack_plus_drain_vectors_per_second': total / drained,
                'including_graph_preparation_vectors_per_second': total / (drained + prep),
                'sum_ack_seconds': ack, 'sum_ack_plus_drain_seconds': drained, 'sum_graph_preparation_seconds': prep,
                'rss_peak_bytes': max((m['rss_peak_bytes'] for m in memory), default=None),
                'cgroup_peak_bytes': max((m['memory.peak'] for m in memory), default=None),
                'query_groups': {group: recall_summary([row for r in selected for row in r['_rows'][group]])
                                 for group in selected[0]['_rows']}}
        summaries['graph_over_baseline'] = {field: summaries['graph'][field] / summaries['baseline'][field]
            for field in ('ack_vectors_per_second', 'ack_plus_drain_vectors_per_second', 'including_graph_preparation_vectors_per_second')}
    for result in results:
        result.pop('_rows', None)
    status = 'fail' if audit.failures else 'incomplete' if audit.missing or len(results) != 4 else 'pass'
    return {'status': status, 'created_utc': datetime.now(timezone.utc).isoformat(),
            'scope': 'Independent read-only ABBA aggregation; source/trace hashes, snapshot truth merge, memory and terminal service checks.',
            'crud_required': require_crud, 'missing': audit.missing, 'failures': audit.failures,
            'routing_pair_agreement_criterion_met': preflight.get('criterion_met') if preflight else None,
            'panel_authentication': {key: {k: v for k, v in value.items() if k != 'cases'} for key, value in audit.panels.items()},
            'launch_cases_hash_omissions': audit.launch_case_hash_omissions,
            'runs': results, 'aggregate': summaries, 'memory_observations': audit.memories,
            'definitions': {'primary_concurrent': 'Query starts inside [producer.started,last_ack), from raw monotonic timestamps.',
                'overlap': 'Any query interval intersects [producer.started,last_ack).',
                'tail': 'Query starts at or after last ACK, may overlap final split drain.',
                'equal_query_recall': 'Mean of each observed query ID mean; complete_64_query_panel states whether all 64 are covered.',
                'phase_timing': 'One writer, wall ns; append includes locks, journal, fsync, encoding and publication. Background split work is not additive.',
                'memory': 'In-process kernel cgroup peak includes filesystem cache; terminal service memory peak is not used.',
                'limitations': 'No 1B qualification; measured frozen113M base with65536 additions per run; assignment agreement differs from document recall.'},
            'proofs': audit.proofs, 'auditor_sha256': sha(__file__)}


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--require-crud', action='store_true')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    result = run(args.require_crud)
    encoded = json.dumps(result, indent=2, allow_nan=False) + '\n'
    if args.output:
        with args.output.open('x') as out:
            out.write(encoded)
    print(encoded, end='')
    raise SystemExit(0 if result['status'] == 'pass' else 2 if result['status'] == 'incomplete' else 1)
