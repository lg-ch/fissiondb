#!/usr/bin/env python3
"""Measure cell-aligned categorical filters on an existing immutable cascade.

Source vectors/codes are read-only. Columns are separate files. Every measurement
runs in a decimal 1 GB cgroup; exhaustive GT generation has a separate budget.
"""
import os
os.environ.update(OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1')
import argparse
import ctypes as C
import fcntl
import json
from pathlib import Path
import random
import time

import numpy as np

from run import Stats, configuration, physical_bytes, resources, save
from static_run import digest, library

HERE = Path(__file__).resolve().parent
DEFAULT_DATA = Path('/home/chatelet/fission-cascade113m-20261117/cascade256')
DEFAULT_BASE = Path('/root/mangrove-datasets/msmarco-e78737fe/base.f16bin')


class CategoryStats(C.Structure):
    _fields_ = [(k, C.c_uint64) for k in (
        'directory_bytes', 'scratch_bytes', 'metadata_reads', 'metadata_bytes',
        'eligible_cells', 'matched_assignments', 'decoded_assignments', 'metadata_ns')]


def bind(path, bits=256):
    lib = library(path, bits)
    lib.sc_category_build.argtypes = [C.c_void_p, C.c_char_p, C.c_char_p, C.c_uint32]
    lib.sc_category_build.restype = C.c_int
    lib.sc_category_open.argtypes = [C.c_void_p, C.c_char_p]
    lib.sc_category_open.restype = C.c_void_p
    lib.sc_category_close.argtypes = [C.c_void_p]
    lib.sc_category_close.restype = None
    lib.sc_category_info.argtypes = [C.c_void_p, C.POINTER(C.c_uint64)]
    lib.sc_category_info.restype = C.c_int
    lib.sc_query_filtered.argtypes = [C.c_void_p, C.c_void_p] + [C.c_uint32] * 3 + [
        C.POINTER(C.c_void_p), C.POINTER(C.c_uint32), C.POINTER(C.c_uint32), C.c_uint32,
        C.c_void_p, C.c_void_p, C.POINTER(Stats), C.POINTER(CategoryStats)]
    lib.sc_query_filtered.restype = C.c_int
    return lib


def identity(paths):
    result = {}
    for path in paths:
        st = path.stat()
        result[str(path)] = dict(device=st.st_dev, inode=st.st_ino, size=st.st_size,
                                 mtime_ns=st.st_mtime_ns)
    return result


def cgroup_check():
    r = resources()
    limit = r.get('memory.max', 'max')
    if limit == 'max' or not 990_000_000 <= int(limit) <= 1_000_000_000:
        raise RuntimeError('Run in a fresh MemoryMax=1000000000 cgroup')
    if r.get('memory.swap.max') != '0':
        raise RuntimeError('MemorySwapMax=0 is required')
    return r


def info(lib, column):
    values = (C.c_uint64 * 6)()
    if lib.sc_category_info(column, values):
        raise RuntimeError('Cannot read category allocation counters')
    return dict(zip(('documents', 'cells', 'cardinality', 'file_bytes',
                     'resident_bytes', 'direct'), map(int, values)))


def inputs(args):
    return [args.base] + [args.data / n for n in ('meta.bin', 'prefix.bin', 'suffix.bin')]


def value_path(study, field):
    path = Path(field['path'])
    return path if path.is_absolute() else study / path


def build(args):
    cgroup_check()
    fields = json.loads((args.study / 'fields.json').read_text())['fields']
    fields_hash = digest(args.study / 'fields.json')
    values_before = identity([value_path(args.study, f) for f in fields])
    output = args.study / 'columns'
    output.mkdir(exist_ok=False)
    before = identity(inputs(args))
    lib_hash = digest(args.library)
    lib = bind(args.library)
    start = time.perf_counter()
    handle = lib.sc_open(os.fsencode(args.data), os.fsencode(args.base))
    if not handle:
        raise RuntimeError('Cannot open cascade')
    opening = time.perf_counter() - start
    after_open = resources()
    reports = []
    try:
        for field in fields:
            cardinality = int(field['cardinality'])
            values = value_path(args.study, field)
            value_before = identity([values])
            path = output / f'field-{cardinality}.cat'
            start = time.perf_counter()
            code = lib.sc_category_build(handle, os.fsencode(values), os.fsencode(path), cardinality)
            seconds = time.perf_counter() - start
            if code:
                raise RuntimeError(f'Category build {cardinality} failed: {code}')
            assert identity([values]) == value_before
            column = lib.sc_category_open(handle, os.fsencode(path))
            if not column:
                raise RuntimeError('Cannot reopen built column')
            try:
                report = dict(cardinality=cardinality, seconds=seconds, info=info(lib, column),
                              resources=resources(), input=value_before)
            finally:
                lib.sc_category_close(column)
            reports.append(report)
            save(output / f'field-{cardinality}.json', report)
            print(json.dumps({k: v for k, v in report.items() if k not in ('resources', 'input')}), flush=True)
    finally:
        lib.sc_close(handle)
    assert identity(inputs(args)) == before
    assert digest(args.library) == lib_hash
    assert identity([value_path(args.study, f) for f in fields]) == values_before
    assert digest(args.study / 'fields.json') == fields_hash
    metadata_paths = [value_path(args.study, f) for f in fields]
    metadata_paths += [output / f'field-{int(f["cardinality"])}.cat' for f in fields]
    save(output / 'build.json', dict(source=before, source_unchanged=True, fields=reports,
         opening_seconds=opening, after_open=after_open, after_close=resources(),
         library_sha256=lib_hash, configuration=configuration(args),
         fields_sha256=fields_hash, metadata_source=identity(metadata_paths)))


def check_predicate(found, field_fds, field_ids, values, lengths):
    """Read only returned IDs; do not map an N-sized metadata table in search."""
    pos = 0
    for field_id, length in zip(field_ids, lengths):
        allowed = set(map(int, values[pos:pos + length]))
        fd = field_fds[int(field_id)]
        for row_id in found:
            raw = os.pread(fd, 4, int(row_id) * 4)
            if len(raw) != 4 or int.from_bytes(raw, 'little') not in allowed:
                raise AssertionError('Returned ID does not satisfy the exact predicate')
        pos += length
    for field_id in field_ids:
        os.posix_fadvise(field_fds[int(field_id)], 0, 0, os.POSIX_FADV_DONTNEED)


def query(args):
    before_open = cgroup_check()
    result_dir = args.study / 'results'
    result_dir.mkdir(exist_ok=True)
    target = result_dir / (args.name + '.jsonl')
    if target.exists() or target.with_suffix('.json').exists():
        raise FileExistsError(target)
    before = identity(inputs(args))
    lib_hash = digest(args.library)
    truth_path = args.study / 'truth.npz'
    truth_hash = digest(truth_path)
    z = np.load(truth_path, allow_pickle=False)
    cases = json.loads((args.study / 'cases.json').read_text())['cases']
    fields = json.loads((args.study / 'fields.json').read_text())['fields']
    cases_hash, fields_hash = digest(args.study / 'cases.json'), digest(args.study / 'fields.json')
    metadata_paths = [value_path(args.study, f) for f in fields]
    metadata_paths += [args.study / 'columns' / f'field-{int(f["cardinality"])}.cat' for f in fields]
    metadata_before = identity(metadata_paths)
    built = json.loads((args.study / 'columns/build.json').read_text())
    if built['metadata_source'] != metadata_before or built['source'] != before or built['fields_sha256'] != fields_hash:
        raise RuntimeError('Metadata no longer matches the completed build')
    truth_proof = json.loads((args.study / 'truth.json').read_text())
    if truth_proof['truth_sha256'] != truth_hash or truth_proof['fields'] != fields:
        raise RuntimeError('Filtered ground truth does not match metadata')
    if any(truth_proof['source'][key] != before[str(args.base)][key]
           for key in ('device', 'inode', 'size', 'mtime_ns')):
        raise RuntimeError('Filtered ground truth belongs to another vector snapshot')
    chosen = np.flatnonzero(z['partitions'] == args.split).tolist()
    if args.count:
        chosen = chosen[:args.count]
    if not chosen:
        raise ValueError('No queries in requested split')
    random.Random(args.order_seed).shuffle(chosen)
    # Materialize small query/GT arrays before the timing loop (npz is compressed).
    arrays = {k: z[k] for k in z.files}
    lib = library(args.library, 256) if args.legacy else bind(args.library)
    start = time.perf_counter()
    handle = lib.sc_open(os.fsencode(args.data), os.fsencode(args.base))
    if not handle:
        raise RuntimeError('Cannot open cascade')
    opening = time.perf_counter() - start
    columns, column_infos, field_fds, evict_fds = {}, {}, {}, []
    summaries = []
    try:
        if lib.rc_configure_io(handle, 2, 32, 0, 1):
            raise RuntimeError('Cannot configure pipelined direct IO')
        columns_start = time.perf_counter()
        if not args.legacy:
            for field in fields:
                c = int(field['cardinality'])
                path = args.study / 'columns' / f'field-{c}.cat'
                column = lib.sc_category_open(handle, os.fsencode(path))
                if not column:
                    raise RuntimeError(f'Cannot open column {c}')
                columns[c] = column
                column_infos[c] = info(lib, column)
                evict_fds.append(os.open(path, os.O_RDONLY))
        columns_seconds = time.perf_counter() - columns_start
        after_open = resources()
        for field in fields:
            p = value_path(args.study, field)
            field_fds[int(field['cardinality'])] = os.open(p, os.O_RDONLY)
        evict_fds += [os.open(p, os.O_RDONLY) for p in inputs(args) if p.name != 'meta.bin']
        if args.legacy and args.cases != ['unfiltered']:
            raise ValueError('Legacy baseline supports only unfiltered search')
        with target.open('x') as stream:
            for name in args.cases:
                case_id = next((i for i, c in enumerate(cases) if c['name'] == name), None)
                if name != 'unfiltered' and case_id is None:
                    raise ValueError(f'Unknown case {name}')
                phase = []
                for qi in chosen:
                    q = np.ascontiguousarray(arrays['queries'][qi], dtype=np.float32)
                    found, scores = np.empty(10, 'u4'), np.empty(10, 'f4')
                    stats, cats = Stats(), CategoryStats()
                    if name == 'unfiltered':
                        field_ids, vals, lens = [], np.zeros(1, 'u4'), np.zeros(1, 'u4')
                        gt = arrays['unfiltered_ids'][qi, :10]
                    else:
                        field_ids = cases[case_id]['fields']
                        lens = np.ascontiguousarray(arrays['predicate_lengths'][case_id, qi, :len(field_ids)], dtype='u4')
                        vals = np.ascontiguousarray(arrays['predicate_values'][case_id, qi, :int(lens.sum())], dtype='u4')
                        gt = arrays['ids'][case_id, qi, :10]
                    pointers = (C.c_void_p * len(field_ids))(*(columns[int(c)] for c in field_ids))
                    evict_start = time.perf_counter()
                    for fd in evict_fds:
                        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
                    eviction_ms = (time.perf_counter() - evict_start) * 1000
                    reads_before = physical_bytes()
                    start = time.perf_counter()
                    if args.legacy:
                        n = lib.sc_query(handle, q.ctypes.data, args.probes, args.pool, args.rerank,
                                         found.ctypes.data, scores.ctypes.data, C.byref(stats))
                    else:
                        n = lib.sc_query_filtered(handle, q.ctypes.data, args.probes, args.pool, args.rerank,
                            pointers, vals.ctypes.data_as(C.POINTER(C.c_uint32)),
                            lens.ctypes.data_as(C.POINTER(C.c_uint32)), len(field_ids),
                            found.ctypes.data, scores.ctypes.data, C.byref(stats), C.byref(cats))
                    ms = (time.perf_counter() - start) * 1000
                    physical = physical_bytes() - reads_before
                    if n != 10 or len(set(map(int, found))) != 10 or not np.isfinite(scores).all():
                        raise RuntimeError(f'Invalid result case={name} query={qi} count={n}')
                    if field_ids:
                        check_predicate(found, field_fds, field_ids, vals, lens)
                    row = dict(case=name, query=int(arrays['query_ids'][qi]), split=args.split,
                        probes=args.probes, pool=args.pool, rerank=args.rerank, legacy=args.legacy,
                        ids=found.tolist(), scores=scores.tolist(),
                        recall=len(set(map(int, found)) & set(map(int, gt))) / 10,
                        ms=ms, eviction_ms_excluded=eviction_ms, physical_read_bytes=physical,
                        stats={k: getattr(stats, k) for k, _ in stats._fields_},
                        categories={k: getattr(cats, k) for k, _ in cats._fields_})
                    stream.write(json.dumps(row) + '\n')
                    phase.append(row)
                    if len(phase) % 16 == 0:
                        stream.flush()
                        save(result_dir / ('progress-' + args.name + '.json'),
                             dict(state='running', case=name, done=len(phase), total=len(chosen)))
                stream.flush()
                summary = dict(case=name, queries=len(phase), probes=args.probes, pool=args.pool,
                    recall=float(np.mean([r['recall'] for r in phase])),
                    p50_ms=float(np.median([r['ms'] for r in phase])),
                    p95_ms=float(np.percentile([r['ms'] for r in phase], 95)),
                    physical_bytes=float(np.mean([r['physical_read_bytes'] for r in phase])),
                    stats={k: float(np.mean([r['stats'][k] for r in phase])) for k, _ in Stats._fields_},
                    categories={k: float(np.mean([r['categories'][k] for r in phase])) for k, _ in CategoryStats._fields_},
                    resources=resources())
                summaries.append(summary)
                print(json.dumps({k: summary[k] for k in ('case', 'queries', 'recall', 'p50_ms', 'p95_ms', 'physical_bytes')}), flush=True)
    finally:
        for fd in evict_fds + list(field_fds.values()):
            os.close(fd)
        for column in columns.values():
            lib.sc_category_close(column)
        lib.sc_close(handle)
    assert identity(inputs(args)) == before
    assert digest(args.library) == lib_hash and digest(truth_path) == truth_hash
    assert identity(metadata_paths) == metadata_before
    assert digest(args.study / 'cases.json') == cases_hash and digest(args.study / 'fields.json') == fields_hash
    after_close = resources()
    events = dict(line.split() for line in after_close['memory.events'].splitlines())
    assert all(int(events[k]) == 0 for k in ('oom', 'oom_kill'))
    report = dict(configuration=configuration(args), library_sha256=lib_hash, truth_sha256=truth_hash,
        cases_sha256=cases_hash, fields_sha256=fields_hash,
        metadata_source=metadata_before, metadata_source_unchanged=True,
        source=before, source_unchanged=True, opening_seconds=opening, columns_opening_seconds=columns_seconds,
        before_open=before_open, after_open=after_open, after_close=after_close,
        affinity=sorted(os.sched_getaffinity(0)), column_infos=column_infos, results=summaries,
        notes=['Synthetic categorical metadata independent of vectors, real query-to-document queries.',
               'Raw-vector/code/column fadvise outside timing; device caches not flushed.',
               'Exact predicate validation reads only returned IDs, outside query timing.',
               'One immutable query handle; live ingestion is not measured by this adapter.'])
    save(target.with_suffix('.json'), report)
    save(result_dir / ('progress-' + args.name + '.json'), dict(state='complete', searches=sum(s['queries'] for s in summaries)))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('phase', choices=['build', 'query'])
    p.add_argument('--study', type=Path, required=True)
    p.add_argument('--library', type=Path, required=True)
    p.add_argument('--data', type=Path, default=DEFAULT_DATA)
    p.add_argument('--base', type=Path, default=DEFAULT_BASE)
    p.add_argument('--name', default='pilot')
    p.add_argument('--cpu', type=int, default=17)
    p.add_argument('--probes', type=int, default=1536)
    p.add_argument('--pool', type=int, default=4000)
    p.add_argument('--rerank', type=int, default=400)
    p.add_argument('--cases', nargs='+', default=['unfiltered'])
    p.add_argument('--split', choices=['calibration', 'validation'], default='validation')
    p.add_argument('--count', type=int)
    p.add_argument('--order-seed', type=int, default=191126)
    p.add_argument('--legacy', action='store_true')
    a = p.parse_args()
    if Path(a.name).name != a.name or a.cpu not in os.sched_getaffinity(0):
        p.error('Invalid name or CPU')
    if a.probes < 1 or a.rerank < 10 or a.pool < 2 * a.rerank or (a.count is not None and a.count < 1):
        p.error('Invalid search configuration')
    os.sched_setaffinity(0, {a.cpu})
    with (a.study / 'run.lock').open('a+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        (build if a.phase == 'build' else query)(a)


if __name__ == '__main__':
    main()
