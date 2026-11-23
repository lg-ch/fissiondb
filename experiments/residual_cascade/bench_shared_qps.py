#!/usr/bin/env python3
"""Measured local concurrency on the existing immutable 113.5M cascade.

Uses the bounded closed-loop scheduler and resource accounting of bench_qps.
No index build, data copy, ingestion, network RPC or query retuning occurs.
"""
import os
os.environ.update(OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1')
import argparse
import fcntl
import json
from pathlib import Path
import sys
import threading
import time

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent/'lexical_cascade'))
import bench_qps as Q
from hybrid_api import StaticCascadeQuery

KIND = 'Static113M shared-session QPS'
DATA = Path('/home/chatelet/fission-cascade113m-20261117/cascade256')
BASE = Path('/root/mangrove-datasets/msmarco-e78737fe/base.f16bin')
WORKLOAD = Path('/root/mangrove-robust-calibration/workload.npz')
REFERENCE = Path('/home/chatelet/fission-cascade113m-20261117/results/final-cascade256-a.jsonl')


def verify(plan):
    if plan['kind'] != KIND:
        raise ValueError('Unexpected benchmark plan')
    for key in ('frozen_sha256', 'input_sha256'):
        for path, digest in plan[key].items():
            if Q.M.digest(path) != digest:
                raise RuntimeError('Frozen source or input changed: '+path)
    Q.L.B.unchanged(plan['immutable_sources'])


def prepare(args):
    # The shared campaign freezes both runners before either starts.
    source = json.loads(args.campaign.read_text())
    Q.verify(source)
    if not (Path(source['source_root'])/'experiments/residual_cascade/bench_shared_qps.py').is_file():
        raise ValueError('Freeze this runner with the hybrid campaign first')
    args.output.mkdir(parents=True, exist_ok=False)
    steps = []
    order = (1, 4) if args.phase == 'pilot' else (() if args.phase in ('cpu-budget','saturation') else (1, 2, 4, 4, 2, 1))
    for ordinal, sessions in enumerate(order):
        steps.append(dict(name=f'shared-{ordinal}-s{sessions}', sessions=sessions,
                          cpus=list(Q.CPUS[:sessions]), mode='shared',
                          seconds=10 if args.phase == 'pilot' else 30))
    if args.phase == 'validation':
        steps += [dict(name='independent-s2', sessions=2, cpus=list(Q.CPUS[:2]),
                       mode='independent', seconds=30),
                  dict(name='shared-s4-c1', sessions=4, cpus=[17]*4,
                       mode='shared', seconds=30)]
    if args.phase == 'cpu-budget':
        steps = [dict(name=f'shared-s4-c2-{i}', sessions=4, cpus=[17,18,17,18],
                      mode='shared', seconds=30) for i in range(2)]
    if args.phase == 'saturation':
        steps = [dict(name=f'shared-s{n}-c2-{i}', sessions=n,
                      cpus=[17,18]*(n//2), mode='shared', seconds=30)
                 for i,n in enumerate((4,8,16,16,8,4))]
        steps += [dict(name=f'shared-s16-c4-{i}', sessions=16,
                       cpus=list(Q.CPUS)*4, mode='shared', seconds=30) for i in range(2)]
    inputs = [DATA/name for name in ('meta.bin', 'prefix.bin', 'suffix.bin')]+[BASE]
    plan = dict(kind=KIND, output=str(args.output), phase=args.phase, steps=steps,
                source_root=source['source_root'], frozen_sha256=source['frozen_sha256'],
                library=source['cascade_library'], data=str(DATA), base=str(BASE),
                workload=str(WORKLOAD), reference=str(REFERENCE),
                input_sha256={str(p): Q.M.digest(p) for p in (WORKLOAD, REFERENCE, args.campaign)},
                immutable_sources={str(p): Q.M.identity(p) for p in inputs},
                cpu_info=Q.cpu_info(Q.CPUS), memory_limit=1_000_000_000,
                documents=113_520_750, probes=1536, pool=4000, rerank=400,
                warmup_queries=16, split='validation',
                notes=['Local static vector API only; no text, ingestion or RPC.',
                       'Independent handles duplicate index RAM on the SAME disk, not distributed replicas.',
                       'All measured responses checked against historical exact IDs/scores and ANN recall.',
                       'No source files copied or modified; all vector reads O_DIRECT.',
                       'Two shared passes per concurrency; independent and one-core overlap are single diagnostics.'])
    Q.write(args.output/'plan.json', plan)
    Q.M.save(args.output/'progress.json', dict(state='prepared'))
    print(json.dumps(dict(plan=str(args.output/'plan.json'), passes=len(steps))))


def checked(value, reference):
    if value['ids'] != reference['ids'] or value['scores'] != reference['scores']:
        raise ValueError('Concurrent query differs from historical serial IDs/scores')
    keys = ('stage1_reads','stage1_bytes','stage1_scored','stage2_reads','stage2_bytes',
            'stage2_scored','rerank_reads','rerank_bytes')
    if any(value['stats'][k] != reference['stats'][k] for k in keys):
        raise ValueError('Concurrent query changed candidates or native IO work')


def _worker(plan_path, name):
    plan = json.loads(plan_path.read_text()); verify(plan)
    item = next(row for row in plan['steps'] if row['name'] == name)
    output = Path(plan['output'])/name; output.mkdir(exist_ok=False)
    os.sched_setaffinity(0, {item['cpus'][0]})
    Q.cpu_info(sorted(set(item['cpus'])))
    before = Q.resource_snapshot(); Q.check_resources(before, plan['memory_limit'])
    with np.load(plan['workload'], allow_pickle=False) as z:
        queries = np.ascontiguousarray(z['queries'], dtype=np.float32)
        truth = z['ids'].copy()
        partitions = z['partitions'].copy()
    requests = np.flatnonzero(partitions == plan['split']).tolist()
    if len(requests) != 600:
        raise ValueError('Expected the fixed 600-query validation panel')
    reference = {r['query']: r for r in Q.rows(Path(plan['reference']))
                 if r['probes'] == 1536 and r['pool'] == 4000 and r['rerank'] == 400}
    if set(requests) != set(reference):
        raise ValueError('Historical panel mismatch')
    # All payload reads are direct; advise away only these immutable file pages.
    eviction = time.perf_counter()
    for path in plan['immutable_sources']:
        with open(path, 'rb') as stream:
            os.posix_fadvise(stream.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
    eviction = time.perf_counter()-eviction
    sessions = []; stop = threading.Event(); abort = threading.Event()
    samples = []; sample_errors = []; monitor = None; query_counts = {}
    def open_index():
        return StaticCascadeQuery(plan['library'], plan['data'], plan['base'],
                                  expected_text_generation=0, expected_documents=plan['documents'],
                                  probes=plan['probes'], pool=plan['pool'], rerank=plan['rerank'])
    try:
        started = time.perf_counter()
        sessions.append(open_index())
        for _ in range(item['sessions']-1):
            sessions.append(sessions[0].fork() if item['mode'] == 'shared' else open_index())
        opening = time.perf_counter()-started
        allocation = [session.session_memory() for session in sessions]
        descriptors = {}
        for session in sessions:
            # Inspect actual process fds, not an assumed mode flag.
            for fd in Path('/proc/self/fd').iterdir():
                try:
                    target = os.readlink(fd)
                    if target not in (plan['base'], str(Path(plan['data'])/'prefix.bin'), str(Path(plan['data'])/'suffix.bin')):
                        continue
                    flags = fcntl.fcntl(int(fd.name), fcntl.F_GETFL)
                    if not flags & os.O_DIRECT or flags & os.O_ACCMODE != os.O_RDONLY:
                        raise RuntimeError('Payload descriptor is not read-only O_DIRECT')
                    descriptors[fd.name] = dict(path=target, flags=flags)
                except FileNotFoundError:
                    continue
        if len(descriptors) != 3*item['sessions']:
            raise RuntimeError('Unexpected number of private payload descriptors')
        after_open = Q.resource_snapshot()
        def call(qi, index):
            start = time.perf_counter()
            ids, scores, stats = sessions[index].search(queries[qi], top_k=10)
            api_ms = (time.perf_counter()-start)*1000
            return Q.plain(dict(ids=ids, scores=scores, stats=stats, api_ms=api_ms))
        def receiver(stream, measured=False):
            def receive(row):
                qi = row.pop('request'); row['query'] = qi
                if measured: query_counts[qi] = query_counts.get(qi, 0)+1
                try:
                    if row['status'] != 'ok':
                        raise RuntimeError(row['error'])
                    checked(row['value'], reference[qi])
                    row['recall_at_10'] = len(set(row['value']['ids']) & set(map(int, truth[qi,:10])))/10
                    if row['recall_at_10'] != reference[qi]['recall']:
                        raise ValueError('GT recall mismatch')
                except BaseException as error:
                    row['validation_error'] = repr(error)
                    raise
                finally:
                    Q.L.append(stream, row)
            return receive
        with (output/'resources.jsonl').open('x') as resource_file:
            def sample():
                try:
                    while not stop.wait(1):
                        value = Q.resource_snapshot(); samples.append(value)
                        Q.L.append(resource_file, value); Q.check_resources(value, plan['memory_limit'])
                except BaseException as error:
                    sample_errors.append(repr(error)); abort.set()
            monitor = threading.Thread(target=sample, name='qps-resource-monitor'); monitor.start()
            with (output/'warmup.jsonl').open('x') as stream:
                warmup = Q.closed_loop(call, requests[:16], workers=item['sessions'], cpus=item['cpus'],
                                       count=16, on_result=receiver(stream), stop_event=abort)
            if not warmup['verified']:
                raise RuntimeError(warmup['errors'])
            measure_before = Q.resource_snapshot()
            with (output/'queries.jsonl').open('x') as stream:
                result = Q.closed_loop(call, requests, workers=item['sessions'], cpus=item['cpus'],
                                       seconds=item['seconds'], on_result=receiver(stream, True), stop_event=abort)
            measure_after = Q.resource_snapshot()
            stop.set(); monitor.join(); monitor = None
        if not result['verified'] or sample_errors:
            raise RuntimeError(dict(query_errors=result['errors'], sampler_errors=sample_errors))
        Q.check_resources(measure_after, plan['memory_limit'])
        all_states = [before, after_open, measure_before, measure_after, *samples]
        Q.write(output/'report.json', dict(verified=True, configuration=item, result=result, warmup=warmup,
            plan_sha256=Q.M.digest(plan_path),
            measured_distinct_queries=len(query_counts), measured_query_counts=query_counts,
            opening_seconds=opening, eviction_seconds=eviction, allocation=allocation,
            shared_native_bytes=allocation[0]['shared_bytes'] if item['mode']=='shared' else sum(a['shared_bytes'] for a in allocation),
            private_native_bytes=sum(a['private_bytes'] for a in allocation),
            direct_descriptors=descriptors, before_open=before, after_open=after_open,
            before_measurement=measure_before, after_measurement=measure_after,
            peak_rss_bytes=max(max(s['rss_bytes'], s['maxrss_bytes']) for s in all_states),
            peak_sampled_pss_bytes=max(s['smaps_rollup']['Pss_bytes'] for s in all_states),
            peak_cgroup_bytes=max(int(s['memory.peak']) for s in all_states)))
    finally:
        stop.set()
        if monitor is not None: monitor.join()
        for session in reversed(sessions): session.close()
    verify(plan)


def worker(plan_path, name):
    try:
        _worker(plan_path, name)
    except BaseException as error:
        output = Path(json.loads(plan_path.read_text())['output'])
        failure = dict(error=repr(error), name=name)
        try: failure['resources'] = Q.resource_snapshot()
        except BaseException as resource_error: failure['resource_error'] = repr(resource_error)
        Q.write(output/('failure-'+name+'.json'), failure)
        raise


def _run(plan_path):
    from measure_category_speed import idle_snapshot, monitored_run
    plan_hash = Q.M.digest(plan_path)
    plan = json.loads(plan_path.read_text()); verify(plan)
    output = Path(plan['output']); completed = []; activity = []; snapshots = []
    if any((output/step['name']).exists() for step in plan['steps']):
        raise FileExistsError('Existing benchmark outputs; preserve rather than rerun')
    try:
        for step in plan['steps']:
            if Q.M.digest(plan_path) != plan_hash: raise RuntimeError('Plan changed')
            verify(plan); snapshots.append(dict(name=step['name'], **idle_snapshot()))
            Q.M.save(output/'progress.json', dict(state='running', name=step['name'], completed=completed))
            cpus = ','.join(map(str, sorted(set(step['cpus'])))); source = Path(plan['source_root'])
            command = ['systemd-run','--user','--wait','--pipe','--collect',
                       '--unit=fission-vector-qps-'+Q.M.digest(plan_path)[:8]+'-'+str(len(completed)),
                       '-p','MemoryMax='+str(plan['memory_limit']),'-p','MemorySwapMax=0',
                       '-p','AllowedCPUs='+cpus,'-p','RuntimeMaxSec=600','--working-directory='+str(source),
                       '/usr/bin/env','PYTHONDONTWRITEBYTECODE=1','OPENBLAS_NUM_THREADS=1','OMP_NUM_THREADS=1',
                       '/usr/bin/python3','-u',str(source/'experiments/residual_cascade/bench_shared_qps.py'),
                       'worker','--plan',str(plan_path),'--name',step['name']]
            monitored_run(command, step['name'], activity)
            report = json.loads((output/step['name']/'report.json').read_text())
            if (not report['verified'] or report['configuration'] != step
                    or report['plan_sha256'] != plan_hash or Q.M.digest(plan_path) != plan_hash):
                raise RuntimeError('Unverified QPS pass or changed plan')
            completed.append(step['name']); snapshots.append(dict(name=step['name']+'-after', **idle_snapshot()))
        verify(plan)
        Q.write(output/'summary.json', dict(verified=True, plan_sha256=Q.M.digest(plan_path),
            passes={name: json.loads((output/name/'report.json').read_text()) for name in completed}))
        Q.M.save(output/'progress.json', dict(state='complete_verified', completed=completed))
    except BaseException as error:
        Q.M.save(output/'progress.json', dict(state='failed', completed=completed, error=repr(error))); raise
    finally:
        Q.M.save(output/'activity.json', activity); Q.M.save(output/'snapshots.json', snapshots)


def run(plan_path):
    output = Path(json.loads(plan_path.read_text())['output'])
    with (output/'controller.lock').open('x+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _run(plan_path)


def main():
    parser = argparse.ArgumentParser(description=__doc__); commands = parser.add_subparsers(dest='action', required=True)
    p = commands.add_parser('prepare'); p.add_argument('--campaign', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True); p.add_argument('--phase', choices=('pilot','validation','cpu-budget','saturation'), required=True)
    p = commands.add_parser('run'); p.add_argument('--plan', type=Path, required=True)
    p = commands.add_parser('worker'); p.add_argument('--plan', type=Path, required=True); p.add_argument('--name', required=True)
    args = parser.parse_args()
    if args.action == 'prepare': prepare(args)
    elif args.action == 'run': run(args.plan)
    else: worker(args.plan, args.name)


if __name__ == '__main__': main()
