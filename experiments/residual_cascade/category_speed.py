#!/usr/bin/env python3
"""Lossless categorical-cascade speed comparisons on an existing frozen study.

All variants use the same source files, query order and search parameters. This
driver never regenerates GT, copies an index, or changes source metadata.
"""
import os
os.environ.update(OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1')
import argparse
import ctypes as C
import fcntl
import gzip
import json
from pathlib import Path
import random
import resource
import time

import numpy as np

from category_run import (CategoryStats, DEFAULT_BASE, DEFAULT_DATA, bind,
                          cgroup_check, check_predicate, identity, info,
                          inputs, value_path)
from run import Stats, configuration, physical_bytes, resources, save
from static_run import digest

DEFAULT_SOURCE = Path('/home/chatelet/fission-cascade-categories-113m-20261119')
PROFILE_NAMES = [name + suffix for name in ('plan', 'io', 'validation', 'decode', 'count')
                 for suffix in ('_wall_ns', '_thread_cpu_ns')]
ALGORITHM_COUNTERS = ('stage1_scored', 'stage2_scored', 'rerank_reads')
IO_COUNTERS = ('stage1_reads', 'stage1_bytes', 'stage2_reads', 'stage2_bytes', 'rerank_bytes')


def environment(args):
    for key in tuple(os.environ):
        if not key.startswith('FISSIONDB_CATEGORY_'):
            continue
        os.environ.pop(key, None)
    if args.metadata_scalar:
        os.environ['FISSIONDB_CATEGORY_SCALAR'] = '1'
    os.environ['FISSIONDB_CATEGORY_DIRECT' if args.metadata_io == 'direct'
               else 'FISSIONDB_CATEGORY_BUFFERED'] = '1'


def load_source(args):
    study = args.source_study
    hashes = {name: digest(study / name) for name in ('truth.npz', 'cases.json', 'fields.json', 'truth.json')}
    with np.load(study / 'truth.npz', allow_pickle=False) as z:
        arrays = {key: z[key] for key in z.files}
    cases = json.loads((study / 'cases.json').read_text())['cases']
    fields = json.loads((study / 'fields.json').read_text())['fields']
    paths = [value_path(study, f) for f in fields]
    paths += [study / 'columns' / f'field-{int(f["cardinality"])}.cat' for f in fields]
    source, metadata = identity(inputs(args)), identity(paths)
    built = json.loads((study / 'columns/build.json').read_text())
    truth = json.loads((study / 'truth.json').read_text())
    if built['metadata_source'] != metadata or built['source'] != source or built['fields_sha256'] != hashes['fields.json']:
        raise RuntimeError('Metadata does not match its completed build')
    if truth['truth_sha256'] != hashes['truth.npz'] or truth['fields'] != fields:
        raise RuntimeError('GT does not match its metadata')
    if any(truth['source'][k] != source[str(args.base)][k] for k in ('device', 'inode', 'size', 'mtime_ns')):
        raise RuntimeError('GT belongs to a different vector snapshot')
    return arrays, cases, fields, source, metadata, paths, hashes


def run(args):
    environment(args)
    before_open = cgroup_check()
    args.output.mkdir(parents=True, exist_ok=True)
    target = args.output / (args.name + '.jsonl')
    if target.exists() or target.with_suffix('.json').exists():
        raise FileExistsError(target)
    arrays, cases, fields, source, metadata, metadata_paths, hashes = load_source(args)
    case_id = next((i for i, case in enumerate(cases) if case['name'] == args.case), None)
    if args.case != 'unfiltered' and case_id is None:
        raise ValueError('Unknown predicate')
    selected = np.flatnonzero(arrays['partitions'] == args.split).tolist()
    if args.count is not None:
        if args.count > len(selected):
            raise ValueError('Insufficient queries')
        selected = selected[:args.count]
    if not selected:
        raise ValueError('Empty query panel')
    random.Random(args.order_seed).shuffle(selected)
    lib_hash = digest(args.library)
    lib = bind(args.library)
    if args.prefix_pages is not None:
        lib.sc_prefix_pages_open.argtypes = [C.c_void_p, C.c_char_p]
        lib.sc_prefix_pages_open.restype = C.c_void_p
        lib.sc_prefix_pages_close.argtypes = [C.c_void_p]
        lib.sc_prefix_pages_close.restype = None
        lib.sc_prefix_pages_info.argtypes = [C.c_void_p, C.POINTER(C.c_uint64)]
        lib.sc_prefix_pages_info.restype = C.c_int
        lib.sc_query_filtered_paged.argtypes = lib.sc_query_filtered.argtypes + [C.c_void_p]
        lib.sc_query_filtered_paged.restype = C.c_int
        pages_before, pages_hash = identity([args.prefix_pages]), digest(args.prefix_pages)
    else:
        pages_before, pages_hash = None, None
    profiler = getattr(lib, 'sc_category_profile', None)
    if profiler:
        profiler.argtypes = [C.POINTER(C.c_uint64)]
        profiler.restype = None
    if args.profile_required and (profiler is None or args.case == 'unfiltered'):
        raise RuntimeError('A filtered query and profile-enabled library are required')
    start = time.perf_counter()
    handle = lib.sc_open(os.fsencode(args.data), os.fsencode(args.base))
    if not handle:
        raise RuntimeError('Cannot open cascade')
    opening = time.perf_counter() - start
    columns, column_infos, value_fds, evict_fds, rows = {}, {}, {}, [], []
    page_handle, page_info = None, None
    try:
        if lib.rc_configure_io(handle, 2, 32, 0, 1):
            raise RuntimeError('Cannot configure pipeline IO')
        start = time.perf_counter()
        for field in fields:
            cardinality = int(field['cardinality'])
            path = args.source_study / 'columns' / f'field-{cardinality}.cat'
            column = lib.sc_category_open(handle, os.fsencode(path))
            if not column:
                raise RuntimeError(f'Cannot open column {cardinality}')
            columns[cardinality] = column
            column_infos[cardinality] = info(lib, column)
            evict_fds.append(os.open(path, os.O_RDONLY))
            value_fds[cardinality] = os.open(value_path(args.source_study, field), os.O_RDONLY)
        columns_seconds = time.perf_counter() - start
        pages_start = time.perf_counter()
        if args.prefix_pages is not None:
            page_handle = lib.sc_prefix_pages_open(handle, os.fsencode(args.prefix_pages))
            if not page_handle:
                raise RuntimeError('Cannot open prefix page checksums')
            values = (C.c_uint64 * 3)()
            if lib.sc_prefix_pages_info(page_handle, values):
                raise RuntimeError('Cannot inspect prefix page checksums')
            page_info = dict(zip(('pages', 'resident_bytes', 'file_bytes'), map(int, values)))
        pages_opening_seconds = time.perf_counter() - pages_start
        after_open = resources()
        evict_fds += [os.open(p, os.O_RDONLY) for p in inputs(args) if p.name != 'meta.bin']
        with target.open('x') as stream:
            for qi in selected:
                q = np.ascontiguousarray(arrays['queries'][qi], dtype='f4')
                found, scores = np.empty(10, 'u4'), np.empty(10, 'f4')
                stats, cats = Stats(), CategoryStats()
                if args.case == 'unfiltered':
                    field_ids, vals, lengths = [], np.zeros(1, 'u4'), np.zeros(1, 'u4')
                    gt = arrays['unfiltered_ids'][qi, :10]
                else:
                    field_ids = cases[case_id]['fields']
                    lengths = np.ascontiguousarray(arrays['predicate_lengths'][case_id, qi, :len(field_ids)], dtype='u4')
                    vals = np.ascontiguousarray(arrays['predicate_values'][case_id, qi, :int(lengths.sum())], dtype='u4')
                    gt = arrays['ids'][case_id, qi, :10]
                pointers = (C.c_void_p * len(field_ids))(*(columns[int(v)] for v in field_ids))
                t = time.perf_counter()
                for fd in evict_fds:
                    os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
                eviction_ms = (time.perf_counter() - t) * 1000
                read_before = physical_bytes()
                cpu_before = resource.getrusage(resource.RUSAGE_SELF)
                t = time.perf_counter()
                call_args = (handle, q.ctypes.data, args.probes, args.pool, args.rerank,
                    pointers, vals.ctypes.data_as(C.POINTER(C.c_uint32)),
                    lengths.ctypes.data_as(C.POINTER(C.c_uint32)), len(field_ids),
                    found.ctypes.data, scores.ctypes.data, C.byref(stats), C.byref(cats))
                n = (lib.sc_query_filtered_paged(*call_args, page_handle) if page_handle
                     else lib.sc_query_filtered(*call_args))
                elapsed = (time.perf_counter() - t) * 1000
                cpu_after = resource.getrusage(resource.RUSAGE_SELF)
                physical = physical_bytes() - read_before
                profile = None
                if profiler and field_ids:
                    values = (C.c_uint64 * 10)()
                    profiler(values)
                    profile = dict(zip(PROFILE_NAMES, map(int, values)))
                    if args.profile_required and not any(values):
                        raise RuntimeError('Library has no active profile instrumentation')
                if n != 10 or len(set(map(int, found))) != 10 or not np.isfinite(scores).all():
                    raise RuntimeError(f'Invalid result count={n}, query={qi}')
                if field_ids:
                    check_predicate(found, value_fds, field_ids, vals, lengths)
                row = dict(query=int(arrays['query_ids'][qi]), case=args.case, split=args.split,
                    variant=args.variant, probes=args.probes, pool=args.pool, rerank=args.rerank,
                    ids=found.tolist(), scores=scores.tolist(),
                    recall=len(set(map(int, found)) & set(map(int, gt))) / 10,
                    ms=elapsed, user_cpu_ms=(cpu_after.ru_utime - cpu_before.ru_utime) * 1000,
                    system_cpu_ms=(cpu_after.ru_stime - cpu_before.ru_stime) * 1000,
                    physical_read_bytes=physical, eviction_ms_excluded=eviction_ms,
                    stats={k: getattr(stats, k) for k, _ in stats._fields_},
                    categories={k: getattr(cats, k) for k, _ in cats._fields_}, profile=profile)
                stream.write(json.dumps(row) + '\n')
                rows.append(row)
                if len(rows) % 16 == 0:
                    stream.flush()
                    save(args.output / ('progress-' + args.name + '.json'),
                         dict(state='running', done=len(rows), total=len(selected)))
        after_query = resources()
    finally:
        for fd in evict_fds + list(value_fds.values()):
            os.close(fd)
        for column in columns.values():
            lib.sc_category_close(column)
        if page_handle:
            lib.sc_prefix_pages_close(page_handle)
        lib.sc_close(handle)
    assert identity(inputs(args)) == source and identity(metadata_paths) == metadata
    assert digest(args.library) == lib_hash
    assert all(digest(args.source_study / name) == h for name, h in hashes.items())
    if args.prefix_pages is not None:
        assert identity([args.prefix_pages]) == pages_before and digest(args.prefix_pages) == pages_hash
    after_close = resources()
    events = dict(line.split() for line in after_close['memory.events'].splitlines())
    assert int(events['oom']) == int(events['oom_kill']) == 0
    summary = dict(case=args.case, variant=args.variant, queries=len(rows),
        recall=float(np.mean([r['recall'] for r in rows])),
        p50_ms=float(np.median([r['ms'] for r in rows])),
        p95_ms=float(np.percentile([r['ms'] for r in rows], 95)),
        user_cpu_ms=float(np.mean([r['user_cpu_ms'] for r in rows])),
        system_cpu_ms=float(np.mean([r['system_cpu_ms'] for r in rows])),
        physical_bytes=float(np.mean([r['physical_read_bytes'] for r in rows])))
    report = dict(configuration=configuration(args), results=summary,
        library_sha256=lib_hash, source=source, metadata_source=metadata, source_unchanged=True,
        metadata_source_unchanged=True, manifest_sha256=hashes,
        before_open=before_open, after_open=after_open, after_query=after_query, after_close=after_close,
        opening_seconds=opening, columns_opening_seconds=columns_seconds, column_infos=column_infos,
        prefix_pages_source=pages_before, prefix_pages_sha256=pages_hash,
        prefix_pages_info=page_info, prefix_pages_opening_seconds=pages_opening_seconds,
        affinity=sorted(os.sched_getaffinity(0)),
        environment={k: os.environ.get(k) for k in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS',
            'FISSIONDB_CATEGORY_DIRECT', 'FISSIONDB_CATEGORY_BUFFERED', 'FISSIONDB_CATEGORY_SCALAR')},
        notes=['Same existing categorical GT and historical query panel; no new independent holdout.',
               'All columns open for every variant, including unfiltered requests.',
               'Eviction, predicate validation and optional profiling getter are outside search wall/CPU timing.',
               'Process CPU includes user/system CPU for process threads, not all disk service time.',
               'Profile-enabled libraries are diagnostic; compare final speed with instrumentation disabled.'])
    save(target.with_suffix('.json'), report)
    save(args.output / ('progress-' + args.name + '.json'), dict(state='complete', searches=len(rows)))
    print(json.dumps(summary), flush=True)


def rows_from(path):
    opener = gzip.open if path.suffix == '.gz' else open
    with opener(path, 'rt') as f:
        return [json.loads(line) for line in f if line.strip()]


def summarize(output, names, source_study, baseline_variant='baseline'):
    with np.load(source_study / 'truth.npz', allow_pickle=False) as z:
        truth = {k: z[k] for k in z.files}
    cases = json.loads((source_study / 'cases.json').read_text())['cases']
    case_index = {case['name']: i for i, case in enumerate(cases)}
    qi_for_id = {int(v): i for i, v in enumerate(truth['query_ids'])}
    hashes = {name: digest(source_study / name) for name in ('truth.npz', 'cases.json', 'fields.json', 'truth.json')}
    failures, rows, reports, common, variants = [], [], {}, None, {}
    if len(names) != len(set(names)):
        failures.append('Duplicate run names')
    for name in names:
        report = json.loads((output / (name + '.json')).read_text())
        reports[name] = report
        config = report['configuration']
        frozen = (report['source'], report['metadata_source'], report['manifest_sha256'])
        if common is None:
            common = frozen
        if frozen != common or report['manifest_sha256'] != hashes or not report['source_unchanged'] or not report['metadata_source_unchanged']:
            failures.append(f'{name}: source/provenance mismatch')
        variant_identity = (report['library_sha256'], config['metadata_scalar'], config['metadata_io'],
                            config['profile_required'], report.get('prefix_pages_sha256'))
        if variants.setdefault(config['variant'], variant_identity) != variant_identity:
            failures.append(f'{name}: variant implementation/configuration changed')
        if report['affinity'] != [config['cpu']]:
            failures.append(f'{name}: invalid affinity')
        for stage in ('before_open', 'after_open', 'after_query', 'after_close'):
            memory = report[stage]
            events = dict(line.split() for line in memory['memory.events'].splitlines())
            if (not 990000000 <= int(memory['memory.max']) <= 1000000000 or memory['memory.swap.max'] != '0'
                    or int(memory['memory.peak']) > int(memory['memory.max']) or int(events['oom']) or int(events['oom_kill'])):
                failures.append(f'{name}: invalid memory/swap/OOM counters')
        selected = np.flatnonzero(truth['partitions'] == config['split'])
        if config['count'] is not None:
            selected = selected[:config['count']]
        expected_ids = {int(truth['query_ids'][i]) for i in selected}
        path = output / (name + '.jsonl')
        if not path.exists():
            path = path.with_suffix('.jsonl.gz')
        measured, seen = rows_from(path), set()
        if len(measured) != len(expected_ids) or not expected_ids:
            failures.append(f'{name}: incomplete panel')
        for row in measured:
            if row['query'] in seen:
                failures.append(f'{name}: duplicate query')
            seen.add(row['query'])
            if any(row[k] != config[k] for k in ('case', 'variant', 'probes', 'pool', 'rerank', 'split')):
                failures.append(f'{name}: row parameters mismatch')
            if row['query'] not in qi_for_id:
                failures.append(f'{name}: unknown query')
                continue
            qi = qi_for_id[row['query']]
            gt = (truth['unfiltered_ids'][qi] if row['case'] == 'unfiltered'
                  else truth['ids'][case_index[row['case']], qi])[:10]
            if row['recall'] != len(set(row['ids']) & set(map(int, gt))) / 10:
                failures.append(f'{name}: incorrect recall')
            if len(row['ids']) != 10 or len(set(row['ids'])) != 10 or len(row['scores']) != 10 or not np.isfinite(row['scores']).all() or np.any(np.diff(row['scores']) > 0):
                failures.append(f'{name}: invalid outputs')
            if not np.isfinite(row['ms']) or row['ms'] <= 0 or any(not np.isfinite(row[k]) or row[k] < 0 for k in ('user_cpu_ms', 'system_cpu_ms', 'physical_read_bytes')):
                failures.append(f'{name}: invalid timing/IO')
            if row['case'] != 'unfiltered' and row['categories']['matched_assignments'] != row['stats']['stage1_scored']:
                failures.append(f'{name}: filter admission mismatch')
            rows.append(dict(row, run=name))
        if seen != expected_ids:
            failures.append(f'{name}: wrong query panel')
    def key(row):
        return (row['case'], row['split'], row['probes'], row['pool'], row['rerank'], row['query'])
    reference = {}
    for row in rows:
        if row['variant'] == baseline_variant:
            reference.setdefault(key(row), row)
    compared, groups, repeat = 0, {}, {}
    for row in rows:
        unique = (row['variant'], *key(row))
        first = repeat.setdefault(unique, row)
        if row['ids'] != first['ids'] or row['scores'] != first['scores'] or any(row['stats'][k] != first['stats'][k] for k in ALGORITHM_COUNTERS + IO_COUNTERS):
            failures.append(f'{row["run"]}: nonrepeatable outputs/candidates')
        if row['variant'] != baseline_variant:
            baseline = reference.get(key(row))
            if baseline is None:
                failures.append(f'{row["run"]}: missing exact-parameter baseline')
            else:
                compared += 1
                if row['ids'] != baseline['ids'] or row['scores'] != baseline['scores'] or any(row['stats'][k] != baseline['stats'][k] for k in ALGORITHM_COUNTERS):
                    failures.append(f'{row["run"]}: changed IDs/scores/candidates')
                checked_io = (IO_COUNTERS[2:] if reports[row['run']]['configuration'].get('prefix_pages') else IO_COUNTERS)
                if any(row['stats'][k] != baseline['stats'][k] for k in checked_io):
                    failures.append(f'{row["run"]}: unexpected suffix/rerank or nonpaged prefix IO change')
        group = (row['case'], row['split'], row['probes'], row['pool'], row['rerank'], row['variant'])
        groups.setdefault(group, []).append(row)
    if not reference or not compared:
        failures.append('A baseline and at least one compared query are required')
    tables = []
    for key_, panel in sorted(groups.items()):
        relevant = [reports[n] for n in sorted({row['run'] for row in panel})]
        base_panel = groups.get((*key_[:-1], baseline_variant), [])
        median = float(np.median([row['ms'] for row in panel]))
        base_median = float(np.median([row['ms'] for row in base_panel])) if base_panel else None
        table = dict(case=key_[0], split=key_[1], probes=key_[2], pool=key_[3], rerank=key_[4], variant=key_[5],
            measurements=len(panel), distinct_queries=len({r['query'] for r in panel}),
            recall=float(np.mean([r['recall'] for r in panel])), p50_ms=median,
            p95_ms=float(np.percentile([r['ms'] for r in panel], 95)),
            median_reduction_percent=(1 - median / base_median) * 100 if base_median else None,
            mean_user_cpu_ms=float(np.mean([r['user_cpu_ms'] for r in panel])),
            mean_system_cpu_ms=float(np.mean([r['system_cpu_ms'] for r in panel])),
            physical_read_bytes=float(np.mean([r['physical_read_bytes'] for r in panel])),
            mean_stats={k: float(np.mean([r['stats'][k] for r in panel])) for k in panel[0]['stats']},
            mean_categories={k: float(np.mean([r['categories'][k] for r in panel])) for k in panel[0]['categories']},
            rss_query_max=max(r['after_query']['rss_bytes'] for r in relevant),
            rss_peak_max=max(r['after_close']['maxrss_bytes'] for r in relevant),
            cgroup_peak_max=max(int(r['after_close']['memory.peak']) for r in relevant),
            cgroup_query_max=max(int(r['after_query']['memory.current']) for r in relevant),
            runs=sorted({r['run'] for r in panel}))
        profiles = [r['profile'] for r in panel if r.get('profile') is not None]
        table['mean_profile'] = {k: float(np.mean([r[k] for r in profiles])) for k in PROFILE_NAMES} if profiles else None
        tables.append(table)
    return dict(verified=not failures, failures=failures, searches=len(rows), comparisons=compared,
        baseline_variant=baseline_variant, results=tables, runs=names,
        notes=['Repeated historical queries and existing filtered GT; no independent new validation.',
               'IDs, scores and candidate counts must be exactly equal at the same search settings.',
               'Only paged variants may change prefix IO; suffix and rerank IO remain identical.',
               'Stage1/stage2 scored counts and rerank counts must remain identical.'])


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='action', required=True)
    r = sub.add_parser('run')
    r.add_argument('--source-study', type=Path, default=DEFAULT_SOURCE)
    r.add_argument('--output', type=Path, required=True)
    r.add_argument('--library', type=Path, required=True)
    r.add_argument('--name', required=True)
    r.add_argument('--variant', required=True)
    r.add_argument('--case', required=True)
    r.add_argument('--data', type=Path, default=DEFAULT_DATA)
    r.add_argument('--base', type=Path, default=DEFAULT_BASE)
    r.add_argument('--cpu', type=int, default=17)
    r.add_argument('--probes', type=int, default=3072)
    r.add_argument('--pool', type=int, default=4000)
    r.add_argument('--rerank', type=int, default=400)
    r.add_argument('--split', choices=['calibration', 'validation'], default='validation')
    r.add_argument('--count', type=int)
    r.add_argument('--order-seed', type=int, default=191126)
    r.add_argument('--metadata-scalar', action='store_true')
    r.add_argument('--metadata-io', choices=['buffered', 'direct'], default='buffered')
    r.add_argument('--profile-required', action='store_true')
    r.add_argument('--prefix-pages', type=Path, help='Optional immutable prefix page-checksum sidecar')
    s = sub.add_parser('summary')
    s.add_argument('--source-study', type=Path, default=DEFAULT_SOURCE)
    s.add_argument('--output', type=Path, required=True, help='Directory containing run artifacts')
    s.add_argument('--names', nargs='+', required=True)
    s.add_argument('--report', type=Path, required=True)
    s.add_argument('--baseline-variant', default='baseline')
    a = p.parse_args()
    if a.action == 'summary':
        result = summarize(a.output, a.names, a.source_study, a.baseline_variant)
        with a.report.open('x') as f:
            json.dump(result, f, indent=2)
            f.write('\n')
        print(json.dumps(result, indent=2))
        if not result['verified']:
            raise SystemExit(1)
    else:
        if Path(a.name).name != a.name or not a.name or a.cpu not in os.sched_getaffinity(0):
            p.error('Invalid name or CPU')
        if a.probes < 1 or a.rerank < 10 or a.pool < 2 * a.rerank or (a.count is not None and a.count < 1):
            p.error('Invalid search parameters')
        os.sched_setaffinity(0, {a.cpu})
        a.output.mkdir(parents=True, exist_ok=True)
        with (a.output / 'run.lock').open('a+b') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            run(a)


if __name__ == '__main__':
    main()
