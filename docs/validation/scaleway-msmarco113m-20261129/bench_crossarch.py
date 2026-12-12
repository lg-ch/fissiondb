"""Read-only 113M cross-architecture measurement; not an acceptance gate.

All 600 audited queries are retained even when IDs, scores or work differ.
Differences are recorded without a tolerance or automatic acceptance decision.

Launch each pass in its own fresh systemd cgroup. This script records cumulative
peaks and initial/final state; it never resets counters in a shared cgroup.
"""
import argparse
import fcntl
import hashlib
import json
import os
import platform
import subprocess
import sys
import sysconfig
import math
import importlib.metadata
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



def write_json(path, value):
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(value, indent=2, allow_nan=False)+'\n')
    os.replace(temporary, path)


def runtime_details(args):
    first_cpu = Path('/proc/cpuinfo').read_text().split('\n\n', 1)[0]
    cpu = {key.strip(): value.strip() for key, value in
           (line.split(':', 1) for line in first_cpu.splitlines() if ':' in line)}
    try:
        version = importlib.metadata.version('fissiondb')
    except importlib.metadata.PackageNotFoundError:
        version = 'source checkout / distribution not installed'
    try:
        compiler = subprocess.run(['cc', '--version'], capture_output=True,
                                  text=True, timeout=10, check=True).stdout.splitlines()[0]
    except (OSError, subprocess.SubprocessError, IndexError) as exc:
        compiler = 'unavailable: '+str(exc)
    keys = ('OMP_NUM_THREADS', 'OMP_THREAD_LIMIT', 'OPENBLAS_NUM_THREADS',
            'MKL_NUM_THREADS', 'OMP_WAIT_POLICY', 'FISSIONDB_INGEST_THREADS',
            'FISSIONDB_DISABLE_AVX512', 'FISSIONDB_ENABLE_AVX512_FLOAT',
            'FISSIONDB_DISABLE_X86_FLOAT', 'CC', 'CFLAGS')
    return dict(platform=platform.platform(), machine=platform.machine(),
                kernel=platform.release(), python=sys.version,
                numpy=np.__version__, fissiondb_distribution=version,
                python_executable=sys.executable,
                python_sysconfig_cflags=sysconfig.get_config_var('CFLAGS'),
                compiler_version=compiler,
                cpu_model=cpu.get('model name', cpu.get('Processor')),
                cpu_flags=cpu.get('flags', cpu.get('Features', '')).split(),
                environment={key: os.environ.get(key) for key in keys},
                declared_source_commit=args.source_commit,
                declared_native_build_flags=args.build_flags,
                script_sha256=sha256_file(Path(__file__)),
                flags_note='Environment and declared build flags are provenance, not binary disassembly proof')


def compare_query(ids, scores, stats, expected, truth_ids):
    reference_ids = list(map(int, expected['ids']))
    reference_scores = list(map(float, expected['scores']))
    reference_map = dict(zip(reference_ids, reference_scores))
    current_map = dict(zip(ids, scores))
    common = [doc for doc in ids if doc in reference_map]
    score_differences = [dict(id=doc, actual=current_map[doc],
                              reference=reference_map[doc],
                              delta=current_map[doc]-reference_map[doc],
                              actual_rank=ids.index(doc),
                              reference_rank=reference_ids.index(doc))
                         for doc in common if current_map[doc] != reference_map[doc]]
    work_differences = {key: dict(actual=stats[key], reference=expected['stats'][key],
                                delta=stats[key]-expected['stats'][key])
                        for key in WORK_COUNTERS if stats[key] != expected['stats'][key]}
    recall = len(set(ids) & set(truth_ids))/10
    reference_recall = len(set(reference_ids) & set(truth_ids))/10
    return dict(ids_equal=ids == reference_ids,
                id_sets_equal=set(ids) == set(reference_ids),
                scores_equal_by_rank=scores == reference_scores,
                common_id_scores_equal=not score_differences,
                work_counts_equal=not work_differences,
                reference_ids=reference_ids, reference_scores=reference_scores,
                only_actual_ids=[doc for doc in ids if doc not in reference_map],
                only_reference_ids=[doc for doc in reference_ids if doc not in current_map],
                common_ids=len(common), score_differences_common_ids=score_differences,
                max_score_abs_diff_common_ids=(max(abs(current_map[doc]-reference_map[doc])
                                                   for doc in common) if common else None),
                work_differences=work_differences, reference_recall=reference_recall,
                recall=recall, recall_delta=recall-reference_recall)


def measured_run(args):
    group = cgroup_path()
    initial = cgroup_state(group)
    require_exclusive_cgroup(initial)
    versions = runtime_details(args)
    write_json(args.output/'progress.json', dict(status='preparing', completed_queries=0, total_queries=600))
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
                raw_ids, raw_scores = np.asarray(ids), np.asarray(scores)
                if (raw_ids.shape != (10,) or raw_ids.dtype.kind not in 'iu' or
                        raw_scores.shape != (10,) or not np.isfinite(raw_scores).all()):
                    raise RuntimeError(f'Invalid IDs or non-finite scores at query {qi}')
                ids, scores = list(map(int, raw_ids)), list(map(float, raw_scores))
                if len(set(ids)) != 10 or any(doc < 0 or doc >= 113520750 for doc in ids):
                    raise RuntimeError(f'Duplicate or out-of-range IDs at query {qi}')
                if not math.isfinite(elapsed) or elapsed <= 0:
                    raise RuntimeError(f'Invalid latency at query {qi}')
                for key in WORK_COUNTERS:
                    value = stats[key]
                    if not isinstance(value, (int, np.integer)) or value < 0:
                        raise RuntimeError(f'Invalid work counter {key} at query {qi}')
                for key, value in stats.items():
                    if isinstance(value, (float, np.floating)) and not math.isfinite(value):
                        raise RuntimeError(f'Non-finite statistic {key} at query {qi}')
                expected = reference[qi]
                comparison = compare_query(ids, scores, stats, expected, list(map(int, truth[qi])))
                row = dict(query=qi, ms=elapsed, ids=ids, scores=scores,
                           recall=comparison['recall'], stats=stats, comparison=comparison)
                rows.append(row)
                log.write(json.dumps(row, allow_nan=False)+'\n')
                if len(rows) % 80 == 0 or len(rows) == len(panel):
                    log.flush()
                    write_json(args.output/'progress.json', dict(
                        status='searching', completed_queries=len(rows), total_queries=len(panel),
                        last_query=qi, recall_so_far=float(np.mean([r['recall'] for r in rows])),
                        queries_with_id_differences=sum(not r['comparison']['ids_equal'] for r in rows),
                        queries_with_score_differences=sum(not r['comparison']['scores_equal_by_rank'] for r in rows),
                        queries_with_work_differences=sum(not r['comparison']['work_counts_equal'] for r in rows)))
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
    if len(rows) != 600 or [row['query'] for row in rows] != panel:
        raise RuntimeError('Missing, duplicated or reordered validation queries')
    comparisons = [row['comparison'] for row in rows]
    identical_ids = all(c['ids_equal'] for c in comparisons)
    identical_scores = all(c['scores_equal_by_rank'] for c in comparisons)
    identical_work = all(c['work_counts_equal'] for c in comparisons)
    nonempty_diffs = [c['max_score_abs_diff_common_ids'] for c in comparisons
                     if c['max_score_abs_diff_common_ids'] is not None]
    comparison_summary = dict(
        reference_recall=float(np.mean([c['reference_recall'] for c in comparisons])),
        recall_delta=float(np.mean([c['recall'] for c in comparisons])-
                           np.mean([c['reference_recall'] for c in comparisons])),
        queries_with_id_differences=sum(not c['ids_equal'] for c in comparisons),
        queries_with_id_set_differences=sum(not c['id_sets_equal'] for c in comparisons),
        queries_with_score_differences_by_rank=sum(not c['scores_equal_by_rank'] for c in comparisons),
        queries_with_common_id_score_differences=sum(not c['common_id_scores_equal'] for c in comparisons),
        queries_with_work_differences=sum(not c['work_counts_equal'] for c in comparisons),
        queries_with_lower_recall=sum(c['recall_delta'] < 0 for c in comparisons),
        queries_with_higher_recall=sum(c['recall_delta'] > 0 for c in comparisons),
        max_score_abs_diff_common_ids=max(nonempty_diffs) if nonempty_diffs else None,
        matching_ids=identical_ids, matching_scores_by_rank=identical_scores,
        matching_work_counts=identical_work,
        work_delta_totals={key:sum(row['stats'][key]-reference[row['query']]['stats'][key]
                                   for row in rows) for key in WORK_COUNTERS},
        work_max_abs_deltas={key:max(abs(row['stats'][key]-reference[row['query']]['stats'][key])
                                    for row in rows) for key in WORK_COUNTERS})
    timings = [row['ms'] for row in rows]
    result = dict(queries=len(rows), recall=float(np.mean([row['recall'] for row in rows])),
        median_ms=float(np.median(timings)), p95_ms=float(np.percentile(timings, 95)),
        opening_seconds=opening, rss_peak_bytes=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024,
        cgroup_peak_bytes=final['memory_peak_bytes'], memory_events=final['memory_events'],
        memory_event_deltas=event_delta, cgroup_initial=initial, cgroup_final=final,
        native_memory=memory, cpu_affinity=final['cpu_affinity'], library=str(args.library),
        library_sha256=library_sha256, historical_inputs=provenance, query_order=panel,
        query_order_sha256=hashlib.sha256(json.dumps(panel, separators=(',', ':')).encode()).hexdigest(),
        input_identities=before,
        matching_ids_scores_and_work_counts=identical_ids and identical_scores and identical_work,
        comparison=comparison_summary, versions=versions,
        measurement_completed=True,
        measurement_status=('complete_identical' if identical_ids and identical_scores and identical_work
                            else 'complete_with_differences'),
        acceptance_decision='Not applied: every difference is reported; no recall or numerical tolerance accepted',
        configuration=dict(mode='cascade', prefix_bits=256, total_bits=512, probes=1536,
                           pool=4000, rerank=400, top_k=10, documents=113520750, dimensions=1024),
        scope='Local vector only; historical600 order, one CPU, direct IO, no ingestion or RPC',
        cgroup_freshness='New exclusive cgroup supplied by launcher; cumulative initial/final state recorded')
    write_json(args.output/'report.json', result)
    write_json(args.output/'progress.json', dict(status=result['measurement_status'],
        completed_queries=600, total_queries=600, recall=result['recall'],
        comparison=comparison_summary, report=str(args.output/'report.json')))
    print(json.dumps(result, allow_nan=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('library', 'data', 'base', 'workload', 'reference', 'output'):
        parser.add_argument('--'+name, type=Path, required=True)
    parser.add_argument('--source-commit', default='not supplied')
    parser.add_argument('--build-flags', default='not supplied')
    args = parser.parse_args()
    if args.output.resolve().is_relative_to(args.data.resolve()):
        raise ValueError('Output must be outside the immutable index directory')
    args.output.mkdir(parents=True, exist_ok=False)
    try:
        measured_run(args)
    except BaseException as exc:
        completed, last = 0, None
        rows_path = args.output/'queries.jsonl'
        if rows_path.exists():
            with rows_path.open() as stream:
                for line in stream:
                    if line.strip():
                        completed += 1
                        try: last = json.loads(line)['query']
                        except (ValueError, KeyError): pass
        failure = dict(status='failed', completed_queries=completed, total_queries=600,
                       last_query=last, error_type=type(exc).__name__, error=str(exc),
                       measurement_completed=False)
        try:
            failure['cgroup_at_failure'] = cgroup_state(cgroup_path())
        except (OSError, RuntimeError, ValueError) as state_error:
            failure['cgroup_read_error'] = str(state_error)
        write_json(args.output/'failure.json', failure)
        write_json(args.output/'progress.json', failure)
        raise


if __name__ == '__main__':
    main()
