"""Explicit read-only 113M release gate; not collected by pytest or normal CI.

Launch each pass in its own fresh systemd cgroup. This script records cumulative
peaks and initial/final state; it never resets counters in a shared cgroup.
"""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import resource
import time

import numpy as np
from fissiondb._cascade_query import StaticCascadeQuery


# Audited historical vector-validation-plan.json, verified against both files.
EXPECTED_SHA256 = {
    'workload': 'cfc717722139d863ff06b7bd65d4e4eb7b83d77ad8ab5252f01c83e652848ce9',
    'reference': '15154c997a011c90e09927db838651287ba74c55cf8ffbb4f418574e7c03d1e5',
}
CONFIG = ('cascade', 256, 1536, 4000, 400)
WORK_COUNTERS = ('stage1_reads', 'stage1_bytes', 'stage1_scored', 'stage2_reads',
                 'stage2_bytes', 'stage2_scored', 'rerank_reads', 'rerank_bytes')


def identity(path):
    s = path.stat()
    return dict(size=s.st_size, device=s.st_dev, inode=s.st_ino,
                mtime_ns=s.st_mtime_ns, ctime_ns=s.st_ctime_ns)


def sha256_file(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        while block := stream.read(1024*1024):
            digest.update(block)
    return digest.hexdigest()


def counters(path):
    return {key: int(value) for key, value in
            (line.split() for line in path.read_text().splitlines())}


def cgroup_path():
    entries = [line[3:] for line in Path('/proc/self/cgroup').read_text().splitlines()
               if line.startswith('0::')]
    if len(entries) != 1:
        raise RuntimeError('A unified cgroup v2 is required')
    return Path('/sys/fs/cgroup') / entries[0].lstrip('/')


def cgroup_state(group):
    # cgroup.procs excludes nested cgroups. Record their population too so a
    # nested benchmark cannot be hidden from the exclusive-process check.
    children = {}
    for child in group.iterdir():
        if child.is_dir() and (child/'cgroup.events').is_file():
            children[child.name] = counters(child/'cgroup.events')
    threads = {}
    for entry in Path('/proc/self/task').iterdir():
        try:
            threads[entry.name] = sorted(os.sched_getaffinity(int(entry.name)))
        except ProcessLookupError:
            pass  # An idle runtime helper may have exited while enumerating.
    return dict(path=str(group), memory_max=(group/'memory.max').read_text().strip(),
        swap_max=(group/'memory.swap.max').read_text().strip(),
        memory_current_bytes=int((group/'memory.current').read_text()),
        memory_peak_bytes=int((group/'memory.peak').read_text()),
        swap_current_bytes=int((group/'memory.swap.current').read_text()),
        memory_events=counters(group/'memory.events'), memory_stat=counters(group/'memory.stat'),
        cpu_stat=counters(group/'cpu.stat'),
        processes=sorted(map(int, (group/'cgroup.procs').read_text().split())),
        child_cgroups=children, cpu_affinity=sorted(os.sched_getaffinity(0)),
        thread_affinities=threads)


def require_exclusive_cgroup(state):
    limit = state['memory_max']
    if limit == 'max' or not 0 < int(limit) <= 1_000_000_000 or state['swap_max'] != '0':
        raise RuntimeError('Run in a fresh <=1GB cgroup without swap')
    if state['processes'] != [os.getpid()] or any(
            child.get('populated') for child in state['child_cgroups'].values()):
        raise RuntimeError('Benchmark cgroup must contain only this Python process')
    if len(state['cpu_affinity']) != 1:
        raise RuntimeError('Pin the Python search thread to one CPU before launch')
    # Record helper affinities without constraining kernel io-wq workers: async
    # disk service is allowed to run elsewhere, as in the historical protocol.
    if state['swap_current_bytes'] or any(state['memory_events'].get(key, 0)
                                        for key in ('oom', 'oom_kill', 'oom_group_kill')):
        raise RuntimeError('Cgroup contains swap or an OOM event; use a fresh cgroup')


def historical_reference(path):
    reference = {}
    with path.open() as stream:
        for line in stream:
            row = json.loads(line)
            config = tuple(row[key] for key in ('mode', 'bits', 'probes', 'pool', 'rerank'))
            if config[2:] != CONFIG[2:]:
                continue
            if config[:2] != CONFIG[:2]:
                raise ValueError('Reference mode/encoded width differs from cascade256')
            query = row['query']
            if type(query) is not int or query in reference:
                raise ValueError('Reference contains a duplicate or invalid query ID')
            reference[query] = row
    # Dict insertion order is the original shuffled historical execution order.
    if set(reference) != set(range(600, 1200)):
        raise ValueError('Historical reference must contain exactly queries 600..1199')
    return reference


def main():
    parser = argparse.ArgumentParser()
    for name in ('library', 'data', 'base', 'workload', 'reference', 'output'):
        parser.add_argument('--'+name, type=Path, required=True)
    args = parser.parse_args()
    group = cgroup_path()
    initial = cgroup_state(group)
    require_exclusive_cgroup(initial)
    provenance = {}
    for name, expected in EXPECTED_SHA256.items():
        path = getattr(args, name)
        actual = sha256_file(path)
        if actual != expected:
            raise ValueError(f'{name} SHA256 differs from the audited historical input')
        provenance[name] = dict(path=str(path.resolve()), sha256=actual, identity=identity(path))
    library_before = identity(args.library)
    library_sha256 = sha256_file(args.library)
    if args.output.resolve().is_relative_to(args.data.resolve()):
        raise ValueError('Output must be outside the immutable index directory')
    args.output.mkdir(parents=True, exist_ok=False)
    inputs = [args.data/name for name in ('meta.bin', 'prefix.bin', 'suffix.bin')]+[args.base]
    before = {str(path): identity(path) for path in inputs}
    with np.load(args.workload, allow_pickle=False) as data:
        queries = np.ascontiguousarray(data['queries'], dtype='f4')
        truth = data['ids'].copy()
        validation = np.flatnonzero(data['partitions'] == 'validation').tolist()
    if (queries.shape != (1200, 1024) or truth.shape != (1200, 10) or
            not np.issubdtype(truth.dtype, np.integer) or not np.isfinite(queries).all() or
            validation != list(range(600, 1200))):
        raise ValueError('Exact historical workload shapes or validation split differ')
    reference = historical_reference(args.reference)
    panel = list(reference)
    for qi in panel:
        gt = list(map(int, truth[qi]))
        if len(set(gt)) != 10 or any(doc < 0 or doc >= 113520750 for doc in gt):
            raise ValueError(f'Invalid exact top-10 ground truth for query {qi}')
        baseline_recall = len(set(reference[qi]['ids']) & set(gt))/10
        if abs(baseline_recall-reference[qi]['recall']) > 1e-12:
            raise ValueError(f'Historical recall differs from exact GT for query {qi}')
    for path in inputs:
        with path.open('rb') as stream:
            os.posix_fadvise(stream.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
    opened = time.perf_counter()
    with StaticCascadeQuery(args.library, args.data, args.base, expected_text_generation=0,
            expected_documents=113520750, probes=1536, pool=4000, rerank=400) as index:
        opening = time.perf_counter()-opened
        payloads = {str(path.resolve()) for path in inputs[1:]}
        checked = 0
        for fd in Path('/proc/self/fd').iterdir():
            try:
                target = os.readlink(fd)
            except FileNotFoundError:
                continue
            if target in payloads:
                flags = fcntl.fcntl(int(fd.name), fcntl.F_GETFL)
                if not flags & os.O_DIRECT or (flags & os.O_ACCMODE) != os.O_RDONLY:
                    raise RuntimeError('Payload is not O_DIRECT/O_RDONLY')
                checked += 1
        if checked != 3:
            raise RuntimeError('Expected exactly three direct payload descriptors')
        rows = []
        with (args.output/'queries.jsonl').open('x') as log:
            for qi in panel:
                began = time.perf_counter()
                ids, scores, stats = index.search(queries[qi])
                elapsed = (time.perf_counter()-began)*1000
                ids, scores = list(map(int, ids)), list(map(float, scores))
                expected = reference[qi]
                if ids != expected['ids'] or scores != expected['scores']:
                    raise RuntimeError(f'Result regression at query {qi}')
                for key in WORK_COUNTERS:
                    if stats[key] != expected['stats'][key]:
                        raise RuntimeError(f'IO/candidate regression {qi}: {key}')
                recall = len(set(ids) & set(map(int, truth[qi])))/10
                row = dict(query=qi, ms=elapsed, ids=ids, scores=scores, recall=recall, stats=stats)
                rows.append(row)
                log.write(json.dumps(row)+'\n')
        memory = index.session_memory()
    if before != {str(path): identity(path) for path in inputs}:
        raise RuntimeError('Immutable inputs changed')
    if library_before != identity(args.library) or any(
            details['identity'] != identity(getattr(args, name)) for name, details in provenance.items()):
        raise RuntimeError('Library or historical inputs changed')
    final = cgroup_state(group)
    require_exclusive_cgroup(final)
    if (initial['path'], initial['memory_max'], initial['swap_max'], initial['cpu_affinity']) != (
            final['path'], final['memory_max'], final['swap_max'], final['cpu_affinity']):
        raise RuntimeError('Cgroup limits or CPU affinity changed during measurement')
    event_delta = {key: value-initial['memory_events'].get(key, 0)
                   for key, value in final['memory_events'].items()}
    if any(value < 0 for value in event_delta.values()):
        raise RuntimeError('Cgroup memory event counters moved backwards')
    timings = [row['ms'] for row in rows]
    result = dict(queries=len(rows), recall=float(np.mean([row['recall'] for row in rows])),
        median_ms=float(np.median(timings)), p95_ms=float(np.percentile(timings, 95)),
        opening_seconds=opening, rss_peak_bytes=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024,
        cgroup_peak_bytes=final['memory_peak_bytes'], memory_events=final['memory_events'],
        memory_event_deltas=event_delta, cgroup_initial=initial, cgroup_final=final,
        native_memory=memory, cpu_affinity=final['cpu_affinity'], library=str(args.library),
        library_sha256=library_sha256, historical_inputs=provenance, query_order=panel,
        query_order_sha256=hashlib.sha256(json.dumps(panel, separators=(',', ':')).encode()).hexdigest(),
        input_identities=before, matching_ids_scores_and_work_counts=True,
        scope='Local vector only; historical600 order, one CPU, direct IO, no ingestion or RPC',
        cgroup_freshness='New exclusive cgroup supplied by launcher; cumulative initial/final state recorded')
    (args.output/'report.json').write_text(json.dumps(result, indent=2)+'\n')
    print(json.dumps(result))


if __name__ == '__main__':
    main()
