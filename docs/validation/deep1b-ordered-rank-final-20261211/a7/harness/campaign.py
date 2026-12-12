#!/usr/bin/env python3
"""Two fresh B passes compared with two closed A passes; noninterleaved, not ABBA."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import time

import numpy as np

from common import (NPROBE, ORDER, RUN_PASS_INDICES, COMPARISON, ROOT, TOTAL_MEMORY, WORK, baseline, helpers, hist, panel, parity,
                    CPU_AFFINITY, CPU_QUOTA_PERCENT, RANK_THREADS, rank_parallel_summary, validate_rank_parallel,
                    read, require, save, score_bits, sha, usb_rows, verify_binding, verify_sources,
                    filter_novelty, novelty_summary, profile_summary, cache_summary, validate_cache,
                    fusion_summary, validate_fusion, require_a7_configuration, served_files,
                    ordered_rank_summary, validate_ordered_rank, require_measured_ordered_rank)


def unit(name):
    properties = ('LoadState', 'ActiveState', 'SubState', 'MainPID', 'InvocationID', 'Result', 'ExecMainStatus',
                  'MemoryMax', 'MemoryHigh', 'MemorySwapMax', 'MemoryPeak', 'CPUQuotaPerSecUSec',
                  'ExecMainStartTimestampMonotonic', 'ExecMainExitTimestampMonotonic')
    command = ['systemctl', '--user', 'show', name]
    for prop in properties:
        command.extend(['-p', prop])
    result = subprocess.run(command, capture_output=True, text=True)
    return dict(row.split('=', 1) for row in result.stdout.splitlines() if '=' in row)


def raw(path):
    return [json.loads(row) for row in Path(path).read_text().splitlines() if row]


def audit(proof, output):
    proof, output = Path(proof), Path(output)
    require_a7_configuration()
    contract = read(proof / 'contract.json'); binding = read(proof / 'binding.json')
    baseline(); verify_sources(contract); verify_binding(binding)
    helper = helpers(); cases, vectors, truth, eligible = panel(); reference = usb_rows()
    state = read(output / 'state.json')
    require(contract['comparison'] == COMPARISON and contract['order'] == list(ORDER) and
            contract['run_pass_indices'] == list(RUN_PASS_INDICES), 'Follow-on contract differs')
    require(len(state['passes']) == 2, 'Campaign has not completed exactly two new B passes')
    require([p['pass_index'] for p in state['passes']] == list(RUN_PASS_INDICES) and
            all(p['variant'] == 'new' for p in state['passes']), 'Only B banks 1 and 2 may run')
    reused = contract['reused_baseline']
    require(reused['comparison'] == COMPARISON and reused['pass_indices'] == [0, 3], 'Reused A evidence differs')
    reports, all_validation, signatures = [], [], []
    previous_exit = 0
    evidence_passes = [(p, True) for p in reused['passes']] + [(p, False) for p in state['passes']]
    for current, is_reused in evidence_passes:
        i, variant = current['pass_index'], current['variant']
        require(current['status'] == 'complete' and variant == ('old' if is_reused else 'new'), 'Pass status/variant differs')
        # Reused services are closed proof receipts; only fresh B services are queried live.
        actual = current['terminal'] if is_reused else unit(current['unit'])
        require(actual['MainPID'] == '0' and actual['SubState'] == 'exited' and actual['Result'] == 'success' and
                actual['ExecMainStatus'] == '0' and actual['InvocationID'] == current['invocation'], 'Pass is not successfully closed')
        if not is_reused:
            previous_exit = max(previous_exit, reused['last_campaign_exit_monotonic'],contract['additional_a5_reference']['last_campaign_exit_monotonic'])
        require(int(actual['ExecMainStartTimestampMonotonic']) >= previous_exit > -1, 'Evidence passes overlap or B predates closed baseline')
        previous_exit = int(actual['ExecMainExitTimestampMonotonic'])
        folder = Path(current['output']); report = read(folder / 'report.json'); capture = read(folder / 'pass-contract.json')
        require(sha(folder / 'report.json') == current['report_sha256'], 'Closed pass report changed')
        require(report['status'] == 'complete' and report['variant'] == variant and report['pass_index'] == i,
                'Failed or misidentified pass')
        source_contract_sha = reused['contract_sha256'] if is_reused else sha(proof / 'contract.json')
        source_binding_sha = reused['binding_sha256'] if is_reused else sha(proof / 'binding.json')
        require(report['source_contract_sha256'] == capture['preparation_sha256'] == source_contract_sha and
                report['binding_sha256'] == capture['binding_sha256'] == source_binding_sha, 'Pass contract/binding differs')
        require(capture['native_library'] == contract['libraries'][variant] and capture['runtime'] == contract['banks'][i]['runtime'] and
                capture['affinity'] == ([5] if is_reused else list(CPU_AFFINITY)), 'Pass native/runtime/CPU differs')
        if not is_reused:
            require(capture['ordered_rank'] == contract['ordered_rank'], 'Pass ordered-rank sidecar/configuration differs')
        rows = raw(folder / 'queries.jsonl')
        expected = [('warmup', p) for p in range(16)] + [('validation', p) for p in range(64, 128)]
        require([(row['phase'], row['position']) for row in rows] == expected, 'Warmup/validation panel or ordering differs')
        measured = []; previous_mask_build = 0; seen_filters = {}
        for sequence, row in enumerate(rows, 1):
            pos = row['position']
            require(row['query_id'] == cases[pos]['query_id'] and row['variant'] == variant and row['pass_index'] == i,
                    'Raw query identity differs')
            helper.validate_hits(row['ids'], row['scores'], row['stats'], cases[pos], eligible[pos], NPROBE)
            require(row['score_bits'] == score_bits(row['scores']), 'Stored score bits differ')
            parity(row, reference[row['query_id']])
            require(row['recall'] == len(set(row['ids']) & set(map(int, truth[pos]))) / 10, 'Raw recall differs')
            mask = row['mask']
            require(mask['mask_queries'] == sequence and mask['last_selected_frozen'] == int(eligible[pos]) and
                    mask['build_ns'] >= previous_mask_build and row['mask_build_ns_delta'] == mask['build_ns'] - previous_mask_build and
                    mask['owned_bytes'] == mask['required_bytes'] > 0 and mask['budget_fallback_filtered_queries'] == 0,
                    'Mask counters/delta/cardinality differ')
            previous_mask_build = mask['build_ns']
            require(row['filter_profile'] is not None and row['filter_profile']['version'] == 1, 'Profile version/availability differs')
            validate_cache(row['filter_cache'], row['filter_profile'], variant == 'new')
            validate_fusion(row.get('filter_fusion'), variant == 'new')
            validate_ordered_rank(row.get('ordered_rank'), variant == 'new')
            if not is_reused:validate_rank_parallel(row['rank_parallel'])
            require(row['filter_novelty'] == filter_novelty(cases[pos]['where'], row['phase'], seen_filters),
                    'Filter novelty does not match actual search history')
            if row['phase'] == 'validation':
                measured.append(row)
        require(len(measured) == 64 and len({row['query_id'] for row in measured}) == 64, 'Validation count/uniqueness differs')
        summary = report['measured_summary']
        require(summary['validation_queries'] == report['validation_rows'] == 64 and
                summary['warmup_queries'] == 16 and report['total_rows'] == 80, 'Pass count summary differs')
        require(summary['served_ms'] == hist(row['served_ms'] for row in measured) and
                summary['recall'] == float(np.mean([row['recall'] for row in measured])), 'Pass aggregation differs')
        require(summary['mask_build_ms'] == hist(row['mask_build_ns_delta'] / 1e6 for row in measured), 'Pass mask aggregation differs')
        expected_profile = profile_summary(measured)
        require(summary['filter_profile'] == expected_profile and summary['filter_cache'] == cache_summary(measured),
                'Pass filter-profile/cache aggregation differs')
        expected_fusion = fusion_summary(measured)
        require(summary.get('filter_fusion') == expected_fusion, 'Pass fusion aggregation differs')
        expected_rank = ordered_rank_summary(measured)
        require(summary.get('ordered_rank') == expected_rank, 'Pass ordered-rank aggregation differs')
        if variant == 'new':
            require_measured_ordered_rank(expected_rank)
            require(summary['rank_parallel']==rank_parallel_summary(measured) and
                    summary['rank_parallel']['queries_using_four_threads']>0, 'Actual four-thread rank execution missing')
            opening = read(folder / 'opening.json')
            require(opening == report['opening'] == summary['opening'] and
                    opening['outside_served_timer'] and opening['included_in_measurement_cgroup'] and
                    opening['index_open_seconds'] == summary['open_seconds'] > 0 and
                    opening['ordered_rank_load_seconds'] > 0 and
                    opening['total_seconds'] >= max(opening['index_open_seconds'], opening['ordered_rank_load_seconds']),
                    'Separate index-opening and sidecar-load evidence differs')
        require(summary['validation_filter_novelty'] == novelty_summary(measured) and
                summary['all_phase_filter_novelty'] == novelty_summary(rows), 'Novel/repeated filter aggregation differs')
        require(summary['closed_loop']['requests'] == 64 and summary['closed_loop']['elapsed_seconds'] > 0 and
                summary['closed_loop']['qps'] == 64 / summary['closed_loop']['elapsed_seconds'], 'Closed-loop QPS differs')
        require(0 <= summary['score_max_absolute_error'] <= 2e-6, 'Post-timing score audit failed')
        memory = read(folder / 'terminal-memory.json')
        require(memory == report['memory'] and 0 < memory['memory.peak'] <= memory['memory.max'] <= TOTAL_MEMORY and
                memory['memory.swap.current'] == memory['memory.swap.max'] == 0 and
                all(memory['memory.events'][k] == 0 for k in ('oom', 'oom_kill', 'oom_group_kill')), 'Memory/swap/OOM contract differs')
        eviction = read(folder / 'pre-open-eviction.json')
        served = list(map(str, served_files(helper, contract['banks'][i]['runtime'], None if is_reused else contract['ordered_rank'])))
        require(eviction['status'] == 'complete' and [r['path'] for r in eviction['files']] == served and
                all(r['after']['resident_pages'] == 0 for r in eviction['files']), 'Cache admission differs')
        for key in ('readers_before', 'readers_after'):
            require(eviction[key]['status'] == 'complete' and eviction[key]['readers'] == eviction[key]['campaign_jobs'] == [], 'Reader admission differs')
        signature = [(r['query_id'], r['ids'], r['score_bits'], r['stats']['entries'], r['stats']['bytes'],
                      r['stats']['snapshot']['filter_cardinality'], r['stats']['snapshot']['journal_bytes']) for r in measured]
        if signatures:
            require(signature == signatures[0], 'Cross-pass IDs/score bits/candidates/filters differ')
        signatures.append(signature); all_validation.extend(measured); reports.append(report)
    grouped = {}
    for variant in ('old', 'new'):
        selected = [r for r in all_validation if r['variant'] == variant]
        runs = [r for r in reports if r['variant'] == variant]
        elapsed = sum(r['measured_summary']['closed_loop']['elapsed_seconds'] for r in runs)
        grouped[variant] = dict(count=128, recall=float(np.mean([r['recall'] for r in selected])),
                               served_ms=hist(r['served_ms'] for r in selected), closed_loop_qps=128 / elapsed,
                               closed_loop_seconds=elapsed, max_rss_bytes=max(r['memory']['rss_peak_bytes'] for r in runs),
                               max_cgroup_bytes=max(r['memory']['memory.peak'] for r in runs),
                               mask_build_ms=hist(r['mask_build_ns_delta'] / 1e6 for r in selected),
                               filter_profile=profile_summary(selected), filter_cache=cache_summary(selected),
                               filter_fusion=fusion_summary(selected),
                               ordered_rank=ordered_rank_summary(selected),
                               validation_filter_novelty=novelty_summary(selected))
    a5=contract['additional_a5_reference'];a5_rows=[];a5_runs=[]
    for current in a5['passes']:
        folder=Path(current['output']);report=read(folder/'report.json')
        require(sha(folder/'report.json')==current['report_sha256'], 'A5 additional reference report changed')
        selected=[r for r in raw(folder/'queries.jsonl') if r['phase']=='validation']
        require(len(selected)==64 and [r['position'] for r in selected]==list(range(64,128)), 'A5 additional reference panel differs')
        for row in selected:parity(row,reference[row['query_id']])
        signature=[(r['query_id'],r['ids'],r['score_bits'],r['stats']['entries'],r['stats']['bytes'],
                    r['stats']['snapshot']['filter_cardinality'],r['stats']['snapshot']['journal_bytes']) for r in selected]
        require(signature==signatures[0], 'A5 additional reference differs from measured exact outputs')
        a5_rows.extend(selected);a5_runs.append(report)
    require(hist(r['served_ms'] for r in a5_rows)==a5['grouped']['served_ms'] and
            float(np.mean([r['recall'] for r in a5_rows]))==a5['grouped']['recall'], 'A5 reused aggregate differs')
    a5_comparison=dict(reference=a5,reference_measurements=128,new_measurements=128,
        median_speedup=a5['grouped']['served_ms']['median']/grouped['new']['served_ms']['median'],
        p95_speedup=a5['grouped']['served_ms']['p95']/grouped['new']['served_ms']['p95'],
        comparison='noninterleaved_with_hardware_budget_change',new_cpu_affinity=list(CPU_AFFINITY),
        new_cpu_quota_percent=CPU_QUOTA_PERCENT,new_rank_threads=RANK_THREADS,context_and_residual_threads=1)
    result = dict(status='pass', count=1_000_000_000, dimensions=96, medium='NVMe', order=list(ORDER),
                  comparison=COMPARISON, interleaved=False, rerun_A=False, run_pass_indices=list(RUN_PASS_INDICES),
                  new_validation_measurements=128, reused_A_validation_measurements=128,
                  validation_measurements=256, unique_validation_queries=64,
                  new_warmup_measurements=32, reused_A_warmup_measurements=32, warmup_measurements=64,
                  no_recalibration=True, nprobe=2048, rerank=400, grouped=grouped,
                  additional_a5_comparison=a5_comparison,additional_reused_a5_validation_measurements=128,
                  rank_parallel=rank_parallel_summary([r for r in all_validation if r['variant']=='new']),
                  candidate_measured_fusion_groups=grouped['new']['filter_fusion']['totals']['fused_groups'],
                  candidate_measured_fallback_groups=grouped['new']['filter_fusion']['totals']['fallback_groups'],
                  candidate_measured_ordered_rank_accelerated_groups=grouped['new']['ordered_rank']['totals']['accelerated_groups'],
                  candidate_measured_ordered_rank_fallback_groups=grouped['new']['ordered_rank']['totals']['fallback_groups'],
                  opening_by_new_pass=[dict(pass_index=r['pass_index'], **r['opening']) for r in reports if r['variant'] == 'new'],
                  ordered_rank_accounting='logical_plane_bytes_upper_bound is a logical scan upper bound including presence-only scans, not actual physical bytes touched or IO; compile_ns/evaluate_ns reset per query; shared_bytes/open_verify_ns describe the index; encompassing profiles are not additive independent costs',
                  admission_difference=contract['admission_difference'],
                  hardware_budget_change=contract['hardware_budget_change'],
                  algorithm_changes=contract['algorithm_changes'],attribution_limit=contract['attribution_limit'],
                  cross_pass_and_usb_ids_score_bits_candidates_filters_identical=True,
                  median_speedup=grouped['old']['served_ms']['median'] / grouped['new']['served_ms']['median'],
                  p95_speedup=grouped['old']['served_ms']['p95'] / grouped['new']['served_ms']['p95'],
                  proof_sha256={str(proof / n): sha(proof / n) for n in ('contract.json', 'binding.json')},
                  passes=state['passes'], reused_baseline=reused, created_ns=time.time_ns(),
                  limitations=['Noninterleaved comparison: A reuses closed a3 campaign-a1 passes 0/3; only two new B passes ran; this is not ABBA and temporal/order effects remain',
                               'Same64 validation queries reused for exact implementation/hardware comparison; no new unbiased ANN tuning claim',
                               'Single-client sequential QPS, not live ingestion or distributed capacity',
                               'Both variants expose profile v1; first predicate occurrence can reuse component postings and is not necessarily fully cold',
                               'Candidate B adds a bounded 256MiB immutable posting cache inside the unchanged 4GB total cap; A has no posting cache',
                               'B query budget is 2.5GB inclusive of index-owned ordered-rank storage; reused A context budget was 1GB; total cgroup cap remains 4GB',
                               'New a7 uses four CPUs/rank threads; additional closed a5 reference used one CPU/rank thread with the same memory/sidecar/ANN settings; comparison is noninterleaved and changes compute budget',
                               'The separately built BSI sidecar is readonly and fully validated at opening; opening and loading are outside served latency but inside measured cgroup accounting',
                               'Reader exclusion is point-in-time and access-limited, with inaccessible processes disclosed'])
    save(output / 'audit.json', result)
    return result


def perform(proof, output, prefix):
    proof, output = Path(proof).absolute(), Path(output).absolute()
    own_group = next(row.split(':', 2)[2] for row in Path('/proc/self/cgroup').read_text().splitlines() if row.startswith('0:'))
    require(not any(part.startswith('fission-') and part.endswith('.service') for part in own_group.split('/')),
            'Name the lightweight coordinator production-deep1b-nvme-campaign-*; sealed reader guard rejects other fission-* units')
    require(re.fullmatch(r'fission-deep1b-nvme-[a-z0-9-]+', prefix), 'Unit prefix must identify this campaign')
    require_a7_configuration()
    require(not output.exists(), 'Campaign output exists; inspect preserved state instead of blind retry')
    lock = (proof / 'campaign.lock').open('a')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    contract = read(proof / 'contract.json'); binding = read(proof / 'binding.json')
    baseline(); verify_sources(contract); verify_binding(binding)
    require(contract['comparison'] == COMPARISON and contract['order'] == list(ORDER) and
            contract['run_pass_indices'] == list(RUN_PASS_INDICES), 'Only the two-B follow-on contract is accepted')
    for i in RUN_PASS_INDICES:
        require(unit(prefix + '-pass' + str(i) + '.service').get('LoadState') == 'not-found', 'Unit already exists')
    output.mkdir(parents=True)
    state = dict(status='running', comparison=COMPARISON, rerun_A=False, proof=str(proof), contract_sha256=sha(proof / 'contract.json'), passes=[], started_ns=time.time_ns())
    save(output / 'state.json', state)
    try:
        for i in RUN_PASS_INDICES:
            variant = 'new'
            folder = output / f'pass{i}-{variant}'
            name = prefix + '-pass' + str(i) + '.service'
            command = ['systemd-run', '--user', '--unit=' + name, '--property=RemainAfterExit=yes',
                       '--property=MemoryMax=4000000000', '--property=MemorySwapMax=0', '--property=CPUQuota=400%',
                       '--property=WorkingDirectory=' + str(ROOT), '--property=StandardOutput=append:' + str(output / f'pass{i}.log'),
                       '--property=StandardError=append:' + str(output / f'pass{i}.log'), '--setenv=OMP_NUM_THREADS=1',
                       '--setenv=OPENBLAS_NUM_THREADS=1', '--setenv=FISSIONDB_INGEST_THREADS=1', '--setenv=PYTHONUNBUFFERED=1',
                       '--setenv=OMP_DYNAMIC=FALSE','--setenv=OMP_THREAD_LIMIT=4',
                       '--setenv=FISSIONDB_ANCHOR_LIBRARY=' + contract['libraries'][variant]['path'],
                       '/usr/bin/taskset', '-c', '5,6,7,8', '/usr/bin/python3', str(WORK / 'worker.py'),
                       '--proof', str(proof), '--pass-index', str(i), '--output', str(folder)]
            entry = dict(pass_index=i, variant=variant, status='launching', unit=name, output=str(folder), command=command)
            state['passes'].append(entry); save(output / 'state.json', state, replace=True)
            launched = subprocess.run(command, capture_output=True, text=True)
            current = unit(name)
            save(output / f'launch-pass{i}.json', dict(command=command, returncode=launched.returncode, stdout=launched.stdout,
                                                     stderr=launched.stderr, unit=current, time_ns=time.time_ns()))
            require(launched.returncode == 0 and current.get('InvocationID'), 'Pass could not launch')
            entry.update(status='running', invocation=current['InvocationID']); save(output / 'state.json', state, replace=True)
            while int(current.get('MainPID', '0')):
                time.sleep(2)
                current = unit(name)
                require(current['InvocationID'] == entry['invocation'], 'Worker restarted unexpectedly')
            save(output / f'terminal-pass{i}.json', current)
            require(current['Result'] == 'success' and current['ExecMainStatus'] == '0' and current['SubState'] == 'exited', 'Worker failed')
            report = read(folder / 'report.json')
            require(report['status'] == 'complete' and report['validation_rows'] == 64, 'Worker report incomplete')
            entry.update(status='complete', report_sha256=sha(folder / 'report.json'), terminal=current)
            save(output / 'state.json', state, replace=True)
        state['status'] = 'measured'; save(output / 'state.json', state, replace=True)
        result = audit(proof, output)
        state.update(status='complete', audit_sha256=sha(output / 'audit.json'), finished_ns=time.time_ns())
        save(output / 'state.json', state, replace=True)
        return result
    except BaseException as exc:
        state.update(status='failed', error=repr(exc), failed_ns=time.time_ns())
        save(output / 'state.json', state, replace=True)
        raise
    finally:
        lock.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('run', 'audit'))
    parser.add_argument('--proof', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--unit-prefix')
    args = parser.parse_args()
    if args.mode == 'run':
        parser.error('--unit-prefix is required for run') if not args.unit_prefix else None
        result = perform(args.proof, args.output, args.unit_prefix)
    else:
        result = audit(args.proof, args.output)
    print(json.dumps(result, allow_nan=False))
