#!/usr/bin/env python3
"""Reproducible numeric/date range study on the existing immutable 113M cascade.

Preparation and exhaustive GT are separate from timed search. Source files are
read-only. New files are exclusive; interrupted preparations are never hidden.
"""
import os
os.environ.update(OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1')
import argparse
import ctypes as C
from contextlib import ExitStack
import fcntl
import hashlib
import json
from pathlib import Path
import resource
import time

import numpy as np

from category_run import (CategoryStats, DEFAULT_BASE, DEFAULT_DATA, cgroup_check,
                          identity, inputs)
from category_truth import (CudaPedantic, MISSING, base_shape, exclusive_json,
                            merge_topk, sha256, snapshot, splitmix64)
from run import Stats, configuration, physical_bytes, resources, save

DEFAULT_SOURCE = Path('/home/chatelet/fission-cascade-categories-113m-20261119')
DEFAULT_PAGES = Path('/home/chatelet/fission-cascade-category-speed-20261119/prefix-pages.bin')
DAY_US = 86_400_000_000
EPOCH_US = 946_684_800_000_000  # 2000-01-01T00:00:00Z
MISSING_SEED = 0x7DC9174BEB56A301
QUERY_SEED = 0xB31A6D2097C4E5F8
CASE_NAMES = ('date-ge', 'date-interval', 'date-strict', 'price-lt',
              'category-date', 'two-ranges')


def transform_values(ids, days, prices):
    """Independent benchmark mapping; values are not derived from ANN cells."""
    ids = np.asarray(ids, dtype=np.uint64)
    days, prices = np.asarray(days), np.asarray(prices)
    if ids.shape != days.shape or ids.shape != prices.shape or np.any(days >= 10000) or np.any(prices >= 100):
        raise ValueError('Invalid categorical source values')
    dates = (np.asarray(days, dtype='<i8') * DAY_US + EPOCH_US).astype('<i8')
    amounts = (np.asarray(prices, dtype='<f8') * .25 - 12.5).astype('<f8')
    valid = ((splitmix64(ids ^ np.uint64(MISSING_SEED)) % np.uint64(100)) != 0).astype('u1')
    return dates, valid, amounts


def make_cases(query_ids, category_targets, selected=CASE_NAMES):
    if not selected or len(set(selected)) != len(selected) or any(x not in CASE_NAMES for x in selected):
        raise ValueError('Invalid case selection')
    if len(query_ids) != len(category_targets):
        raise ValueError('Category targets do not match queries')
    result = []
    for name in selected:
        predicates = []
        for qi, qid in enumerate(query_ids):
            h = int(splitmix64(np.array([int(qid) ^ QUERY_SEED], dtype=np.uint64))[0])
            midpoint = 4500 + h % 1000
            start = 100 + (h >> 16) % 9600
            day = 1 + (h >> 32) % 9998
            price_limit = ((h >> 48) % 5 - 2) * .25
            categories, ranges = [], []
            if name == 'date-ge':
                ranges = [dict(field='published_at', condition={'gte': EPOCH_US + midpoint * DAY_US})]
            elif name in ('date-interval', 'category-date'):
                ranges = [dict(field='published_at', condition={'gte': EPOCH_US + start * DAY_US,
                                                                 'lt': EPOCH_US + (start + 100) * DAY_US})]
                if name == 'category-date':
                    categories = [dict(field=2, values=[int(category_targets[qi])])]
            elif name == 'date-strict':
                ranges = [dict(field='published_at', condition={'gt': EPOCH_US + (day - 1) * DAY_US,
                                                                 'lt': EPOCH_US + (day + 1) * DAY_US})]
            elif name == 'price-lt':
                ranges = [dict(field='price', condition={'lt': price_limit})]
            elif name == 'two-ranges':
                ranges = [dict(field='published_at', condition={'gte': EPOCH_US + start * DAY_US,
                                                                 'lte': EPOCH_US + (start + 199) * DAY_US}),
                          dict(field='price', condition={'lt': price_limit})]
            predicates.append(dict(categories=categories, ranges=ranges))
        result.append(dict(name=name, predicates=predicates))
    return result


def predicate_mask(predicate, columns, valid):
    """Oracle semantics, independent of the C range-predicate encoder."""
    size = len(next(iter(columns.values())))
    result = np.ones(size, dtype=bool)
    for cat in predicate['categories']:
        result &= np.isin(columns[str(cat['field'])], cat['values'])
    for clause in predicate['ranges']:
        name, condition = clause['field'], clause['condition']
        if not condition or any(k not in ('gt', 'gte', 'lt', 'lte') for k in condition):
            raise ValueError('Invalid oracle range condition')
        values = columns[name]
        result &= valid[name]
        for operation, bound in condition.items():
            if operation == 'gt': result &= values > bound
            elif operation == 'gte': result &= values >= bound
            elif operation == 'lt': result &= values < bound
            else: result &= values <= bound
    return result


def field_paths(directory, fields):
    paths = {}
    for field in fields:
        for key in ('path', 'validity_path'):
            if field.get(key):
                path = Path(field[key])
                paths[(field['name'], key)] = path if path.is_absolute() else directory / path
    return paths


def generate_values(args):
    before_memory = cgroup_check()
    n, d = base_shape(args.base)
    source_before = identity(inputs(args))
    original = json.loads((args.source_study / 'fields.json').read_text())
    if original['source'] != snapshot(args.base):
        raise RuntimeError('Categorical source belongs to a different corpus')
    source_fields = {int(f['cardinality']): f for f in original['fields']}
    source_paths = {c: args.source_study / source_fields[c]['path'] for c in (2, 100, 10000)}
    source_columns = identity(source_paths.values())
    if any(p.stat().st_size != n * 4 for p in source_paths.values()):
        raise ValueError('Wrong raw category size')
    exclusive_json(args.output / 'values-started.json', dict(configuration=configuration(args), source=source_before))
    fields = [dict(name='published_at', kind=3, dtype='<i8', path='published_at.i64',
                   validity_path='published_at.valid8', epoch_us=EPOCH_US, step_us=DAY_US,
                   missing_rule='SplitMix64(document_id XOR seed) modulo 100 == 0', missing_seed=MISSING_SEED),
              dict(name='price', kind=2, dtype='<f8', path='price.f64', validity_path=None)]
    hashes = {name: hashlib.sha256() for name in ('published_at', 'validity', 'price')}
    input_hashes = {c: hashlib.sha256() for c in (100, 10000)}
    start, missing = time.perf_counter(), 0
    with ExitStack() as stack:
        ins = {c: stack.enter_context(source_paths[c].open('rb', buffering=0)) for c in (100, 10000)}
        outs = {name: stack.enter_context((args.output / path).open('xb', buffering=0))
                for name, path in [('published_at', 'published_at.i64'), ('validity', 'published_at.valid8'), ('price', 'price.f64')]}
        for offset in range(0, n, args.block_rows or (1 << 20)):
            size = min(args.block_rows or (1 << 20), n - offset)
            raw = {c: f.read(size * 4) for c, f in ins.items()}
            if any(len(x) != size * 4 for x in raw.values()): raise ValueError('Truncated source column')
            for c, data in raw.items(): input_hashes[c].update(data)
            dates, valid, prices = transform_values(np.arange(offset, offset + size, dtype=np.uint64),
                np.frombuffer(raw[10000], '<u4'), np.frombuffer(raw[100], '<u4'))
            missing += size - int(valid.sum())
            for name, values in [('published_at', dates), ('validity', valid), ('price', prices)]:
                data = values.tobytes()
                if outs[name].write(data) != len(data): raise OSError('Short column write')
                hashes[name].update(data)
            for f in outs.values():
                os.fdatasync(f.fileno())
                os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
            for f in ins.values(): os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
            save(args.output / 'values-progress.json', dict(rows=offset + size, total=n))
        for f in outs.values(): os.fsync(f.fileno())
    if identity(inputs(args)) != source_before or identity(source_paths.values()) != source_columns:
        raise RuntimeError('Source changed during field generation')
    for c, h in input_hashes.items():
        if h.hexdigest() != source_fields[c]['sha256']: raise RuntimeError('Source column hash mismatch')
    for field in fields:
        field['sha256'] = hashes[field['name']].hexdigest()
        field['bytes'] = (args.output / field['path']).stat().st_size
        if field['validity_path']:
            field['validity_sha256'] = hashes['validity'].hexdigest()
            field['missing_count'] = missing
    report = dict(format_version=1, N=n, D=d, fields=fields, source=source_before,
        source_columns=source_columns, source_fields_sha256=sha256(args.source_study / 'fields.json'),
        category=dict(name='2', path=str(source_paths[2]), sha256=source_fields[2]['sha256']),
        seconds=time.perf_counter()-start, before_memory=before_memory, after_memory=resources(),
        notes=['Dates and prices are synthetic functions of the original independent categorical columns.',
               'Date missingness is independent of those columns; validity bytes are 0/1.',
               'Price values are exact multiples of 0.25; all prices are present and finite.'])
    exclusive_json(args.output / 'fields.json', report)
    save(args.output / 'values-progress.json', dict(complete=True, rows=n, seconds=report['seconds']))
    print(json.dumps(dict(complete=True, rows=n, seconds=report['seconds'], missing=missing)), flush=True)


def exhaustive(base, queries, directory, fields, category, cases, *, block_rows=32768,
               backend='cuda', progress=None):
    """Exhaustive cosine scan; native index/range code is never called here."""
    n, dimension = base_shape(base)
    qraw = np.asarray(queries)
    if backend not in ('cpu', 'cuda') or block_rows < 1 or qraw.ndim != 2 or qraw.shape[1] != dimension or not len(qraw):
        raise ValueError('Invalid exhaustive scan configuration')
    if not np.isfinite(qraw).all() or any(len(c['predicates']) != len(qraw) for c in cases):
        raise ValueError('Invalid query/predicate panel')
    dtype = np.float32 if backend == 'cuda' else np.float64
    q = qraw.astype(dtype); qnorm = np.linalg.norm(q, axis=1, keepdims=True)
    if np.any(qnorm <= 0) or not np.isfinite(qnorm).all(): raise ValueError('Invalid query norm')
    q /= qnorm
    paths = field_paths(directory, fields); paths[('2', 'path')] = Path(category['path'])
    expected = {(f['name'], 'path'): f['sha256'] for f in fields}
    expected.update({(f['name'], 'validity_path'): f['validity_sha256'] for f in fields if f.get('validity_path')})
    expected[('2', 'path')] = category['sha256']
    before = identity([base, *paths.values()])
    hashes = {k: hashlib.sha256() for k in paths}; base_hash = hashlib.sha256()
    ids = np.full((len(cases), len(q), 10), MISSING, np.uint32)
    scores = np.full(ids.shape, -np.inf, dtype); counts = np.zeros(ids.shape[:2], np.uint64)
    gpu = CudaPedantic(q, block_rows, dimension) if backend == 'cuda' else None
    start, max_error = time.perf_counter(), 0.0
    try:
        with ExitStack() as stack:
            stream = stack.enter_context(Path(base).open('rb', buffering=0)); base_hash.update(stream.read(8))
            files = {k: stack.enter_context(p.open('rb', buffering=0)) for k, p in paths.items()}
            for offset in range(0, n, block_rows):
                size = min(block_rows, n - offset); raw = stream.read(size * dimension * 2)
                if len(raw) != size * dimension * 2: raise ValueError('Truncated vector corpus')
                base_hash.update(raw); original = np.frombuffer(raw, '<f2').reshape(size, dimension)
                x = original.astype(dtype); norms = np.linalg.norm(x, axis=1, keepdims=True)
                if np.any(norms <= 0) or not np.isfinite(norms).all(): raise ValueError('Invalid corpus vector')
                x /= norms; batch_scores = gpu.score(x) if gpu else q @ x.T
                if offset == 0 or offset // block_rows % 256 == 0:
                    q64 = qraw[:8].astype(np.float64); q64 /= np.linalg.norm(q64, axis=1, keepdims=True)
                    x64 = original[:128].astype(np.float64); x64 /= np.linalg.norm(x64, axis=1, keepdims=True)
                    error = float(np.max(np.abs(batch_scores[:8, :128] - q64 @ x64.T)))
                    max_error = max(max_error, error)
                    if error > 2e-6: raise RuntimeError('CUDA/float64 cosine check failed')
                columns, valid = {}, {}
                for key, f in files.items():
                    name, role = key
                    dt = 'u1' if role == 'validity_path' else ('<u4' if name == '2' else next(v['dtype'] for v in fields if v['name'] == name))
                    data = f.read(size * np.dtype(dt).itemsize)
                    if len(data) != size * np.dtype(dt).itemsize: raise ValueError('Truncated predicate input')
                    hashes[key].update(data); values = np.frombuffer(data, dt)
                    if role == 'validity_path':
                        if np.any(values > 1): raise ValueError('Nonboolean validity')
                        valid[name] = values.astype(bool)
                    else: columns[name] = values
                for field in fields: valid.setdefault(field['name'], np.ones(size, bool))
                if not np.isfinite(columns['price'][valid['price']]).all(): raise ValueError('Nonfinite price')
                for ci, case in enumerate(cases):
                    for qi, predicate in enumerate(case['predicates']):
                        positions = np.flatnonzero(predicate_mask(predicate, columns, valid)); counts[ci, qi] += len(positions)
                        if len(positions):
                            ids[ci, qi], scores[ci, qi] = merge_topk(ids[ci, qi], scores[ci, qi],
                                (positions + offset).astype(np.uint32), batch_scores[qi, positions], 10)
                if offset // block_rows % 16 == 0 or offset + size == n:
                    for f in (stream, *files.values()): os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
                    if progress: progress(rows=offset + size, total=n, seconds=time.perf_counter()-start)
    finally:
        if gpu: gpu.close()
    if identity([base, *paths.values()]) != before: raise RuntimeError('GT source changed')
    if any(hashes[k].hexdigest() != h for k, h in expected.items()): raise RuntimeError('GT metadata SHA-256 mismatch')
    return ids, scores, counts, dict(backend=backend, source=before, source_unchanged=True,
        source_sha256=base_hash.hexdigest(), rows=n, dimension=dimension, queries=len(q), cases=len(cases),
        seconds=time.perf_counter()-start, max_cosine_error_vs_float64=max_error, resources=resources(),
        math='FP32 cuBLAS PEDANTIC; TF32 disabled' if gpu else 'CPU float64 cosine',
        ties='Ascending document ID within reference arithmetic',
        caveat='Exhaustive source scan, not an ANN candidate set; floating-point precision is explicit.')


def generate_truth(args):
    memory = resources()
    if memory.get('memory.max') == 'max' or int(memory.get('memory.max', 0)) > 8_000_000_000 or memory.get('memory.swap.max') != '0':
        raise RuntimeError('GT requires a cgroup with at most 8 GB and zero swap')
    manifest = json.loads((args.output / 'fields.json').read_text())
    if manifest['source'] != identity(inputs(args)): raise RuntimeError('Fields belong to another source snapshot')
    fields_hash, source_truth_hash = sha256(args.output / 'fields.json'), sha256(args.source_study / 'truth.npz')
    with np.load(args.source_study / 'truth.npz', allow_pickle=False) as z:
        selected = np.concatenate([np.flatnonzero(z['partitions'] == s)[:n]
            for s, n in [('calibration', 16), ('validation', 64)]])
        if len(selected) != 80: raise ValueError('Expected existing 16+64 query panel')
        queries, query_ids, partitions = z['queries'][selected], z['query_ids'][selected], z['partitions'][selected]
        old_cases = json.loads((args.source_study / 'cases.json').read_text())['cases']
        eq2 = next(i for i, c in enumerate(old_cases) if c['name'] == 'eq-2')
        targets = z['predicate_values'][eq2, selected, 0]
        unfiltered = z['unfiltered_ids'][selected]
    cases = make_cases(query_ids, targets, args.cases)
    exclusive_json(args.output / 'truth-started.json', dict(configuration=configuration(args), source=manifest['source']))
    exclusive_json(args.output / 'cases.json', dict(cases=cases, query_ids=query_ids.tolist(), partitions=partitions.tolist()))
    ids, scores, counts, report = exhaustive(args.base, queries, args.output, manifest['fields'], manifest['category'], cases,
        block_rows=args.block_rows or 32768, backend=args.backend,
        progress=lambda **kw: save(args.output / 'truth-progress.json', kw))
    original_proof = json.loads((args.source_study / 'truth.json').read_text())
    if report['source_sha256'] != original_proof['source_sha256']: raise RuntimeError('Vector source SHA-256 changed')
    if sha256(args.output / 'fields.json') != fields_hash or sha256(args.source_study / 'truth.npz') != source_truth_hash:
        raise RuntimeError('Query/field manifest changed during GT')
    with (args.output / 'truth.npz').open('xb') as f:
        np.savez(f, queries=queries, query_ids=query_ids, partitions=partitions,
                 ids=ids, scores=scores, match_counts=counts, unfiltered_ids=unfiltered)
        f.flush(); os.fsync(f.fileno())
    report.update(configuration=configuration(args), fields_sha256=fields_hash, source_truth_sha256=source_truth_hash,
        cases_sha256=sha256(args.output / 'cases.json'), truth_sha256=sha256(args.output / 'truth.npz'),
        calibration_queries=16, validation_queries=64, minimum_match_count=int(counts.min()),
        cases=[c['name'] for c in cases], notes=['Same historical query panel; no new independent holdout.'])
    exclusive_json(args.output / 'truth.json', report)
    save(args.output / 'truth-progress.json', dict(complete=True, rows=report['rows'], seconds=report['seconds']))
    print(json.dumps(dict(complete=True, seconds=report['seconds'], minimum_match_count=int(counts.min()))), flush=True)


def range_info(lib, handle):
    values = (C.c_uint64 * 6)()
    if lib.sc_range_info(handle, values): raise RuntimeError('Cannot inspect range column')
    return dict(zip(('documents', 'cells', 'kind', 'file_bytes', 'resident_bytes', 'direct'), map(int, values)))


def strict_build_resources():
    """Validate every persisted build-memory snapshot, including its peak."""
    sample = cgroup_check()
    events = dict(line.split() for line in sample['memory.events'].splitlines())
    if int(sample['memory.peak']) > int(sample['memory.max']):
        raise RuntimeError('Build memory peak exceeded its cgroup limit')
    if int(events['oom']) or int(events['oom_kill']):
        raise RuntimeError('OOM during build')
    return sample


def load_fields(args):
    manifest = json.loads((args.output / 'fields.json').read_text())
    if manifest['source'] != identity(inputs(args)): raise RuntimeError('Source index changed')
    paths = field_paths(args.output, manifest['fields'])
    paths[('2', 'path')] = Path(manifest['category']['path'])
    return manifest, paths, identity(paths.values()), sha256(args.output / 'fields.json')


def build_columns(args):
    from range_api import bind
    before_memory = strict_build_resources()
    manifest, paths, raw_before, fields_hash = load_fields(args)
    target = args.output / 'columns'; target.mkdir(exist_ok=False)
    library_hash = sha256(args.library); lib = bind(args.library)
    start = time.perf_counter(); index = lib.sc_open(os.fsencode(args.data), os.fsencode(args.base))
    opening = time.perf_counter() - start
    if not index: raise RuntimeError('Cannot open source index')
    after_open, reports = strict_build_resources(), []
    try:
        for field in manifest['fields']:
            name = field['name']; output = target / (name + '.range')
            validity = paths.get((name, 'validity_path'))
            start = time.perf_counter()
            code = lib.sc_range_build(index, os.fsencode(paths[(name, 'path')]),
                os.fsencode(validity) if validity else None, os.fsencode(output), field['kind'])
            seconds = time.perf_counter() - start
            if code: raise RuntimeError(f'Range build failed for {name}: {code}')
            column = lib.sc_range_open(index, os.fsencode(output))
            if not column: raise RuntimeError('Cannot reopen built column')
            try:
                report = dict(name=name, seconds=seconds, info=range_info(lib, column),
                    resources=strict_build_resources(), sha256=sha256(output))
            finally: lib.sc_range_close(column)
            reports.append(report); exclusive_json(target / (name + '.json'), report)
            print(json.dumps(dict(name=name, seconds=seconds, info=report['info'])), flush=True)
    finally: lib.sc_close(index)
    if identity(inputs(args)) != manifest['source'] or identity(paths.values()) != raw_before:
        raise RuntimeError('Source changed during column build')
    if sha256(args.library) != library_hash or sha256(args.output / 'fields.json') != fields_hash:
        raise RuntimeError('Build input hash changed')
    after_close = strict_build_resources()
    exclusive_json(target / 'build.json', dict(source=manifest['source'], raw_source=raw_before,
        fields_sha256=fields_hash, library_sha256=library_hash, opening_seconds=opening,
        before_open=before_memory, after_open=after_open, after_close=after_close, fields=reports,
        columns_source=identity([target / (f['name'] + '.range') for f in manifest['fields']]),
        source_unchanged=True, configuration=configuration(args)))


def query(args):
    from range_api import RangePredicate, bind, predicate
    for key in tuple(os.environ):
        if key.startswith(('FISSIONDB_CATEGORY_', 'FISSIONDB_RANGE_')): os.environ.pop(key, None)
    os.environ['FISSIONDB_CATEGORY_BUFFERED'] = '1'
    before_open = cgroup_check()
    manifest, raw_paths, raw_before, fields_hash = load_fields(args)
    build = json.loads((args.output / 'columns/build.json').read_text())
    columns_paths = [args.output / 'columns' / (f['name'] + '.range') for f in manifest['fields']]
    cat_path = args.source_study / 'columns/field-2.cat'
    if build['source'] != manifest['source'] or build['raw_source'] != raw_before or build['fields_sha256'] != fields_hash:
        raise RuntimeError('Range build provenance mismatch')
    if build['columns_source'] != identity(columns_paths): raise RuntimeError('Range column changed')
    original_build = json.loads((args.source_study / 'columns/build.json').read_text())
    if original_build['metadata_source'][str(cat_path)] != identity([cat_path])[str(cat_path)]:
        raise RuntimeError('Categorical column changed')
    hashes = {name: sha256(args.output / name) for name in ('fields.json', 'cases.json', 'truth.json', 'truth.npz')}
    proof = json.loads((args.output / 'truth.json').read_text())
    if (proof['source'] != identity([args.base, *raw_paths.values()]) or proof['truth_sha256'] != hashes['truth.npz']
            or proof['fields_sha256'] != hashes['fields.json'] or proof['cases_sha256'] != hashes['cases.json']):
        raise RuntimeError('Range GT provenance mismatch')
    cases = json.loads((args.output / 'cases.json').read_text())['cases']
    ci = next((i for i, c in enumerate(cases) if c['name'] == args.case), None)
    if ci is None: raise ValueError('Unknown case')
    with np.load(args.output / 'truth.npz', allow_pickle=False) as z: truth = {k: z[k] for k in z.files}
    selected = np.flatnonzero(truth['partitions'] == args.split).tolist()
    if args.count is not None:
        if args.count > len(selected): raise ValueError('Insufficient query panel')
        selected = selected[:args.count]
    import random
    random.Random(args.order_seed).shuffle(selected)
    target = args.output / (args.name + '.jsonl')
    if target.exists() or target.with_suffix('.json').exists(): raise FileExistsError(target)
    library_hash = sha256(args.library); pages_hash = sha256(args.prefix_pages) if args.mode == 'paged' else None
    lib = bind(args.library)
    lib.sc_prefix_pages_open.argtypes = [C.c_void_p, C.c_char_p]; lib.sc_prefix_pages_open.restype = C.c_void_p
    lib.sc_prefix_pages_close.argtypes = [C.c_void_p]; lib.sc_prefix_pages_close.restype = None
    lib.sc_prefix_pages_info.argtypes = [C.c_void_p, C.POINTER(C.c_uint64)]; lib.sc_prefix_pages_info.restype = C.c_int
    start = time.perf_counter(); index = lib.sc_open(os.fsencode(args.data), os.fsencode(args.base))
    opening = time.perf_counter() - start
    if not index: raise RuntimeError('Cannot open cascade')
    ranges, cat, pages, descriptors, evict, raw_fds, rows = {}, None, None, {}, [], {}, []
    metadata_source = identity([cat_path, *columns_paths]); page_info = None
    try:
        if lib.rc_configure_io(index, 2, 32, 0, 1): raise RuntimeError('Cannot configure vector IO')
        start = time.perf_counter()
        cat = lib.sc_category_open(index, os.fsencode(cat_path))
        if not cat: raise RuntimeError('Cannot open category 2')
        for field, path in zip(manifest['fields'], columns_paths):
            column = lib.sc_range_open(index, os.fsencode(path))
            if not column: raise RuntimeError('Cannot open range field')
            ranges[field['name']] = column; descriptors[field['name']] = range_info(lib, column)
        metadata_opening = time.perf_counter() - start
        start = time.perf_counter()
        if args.mode == 'paged':
            pages = lib.sc_prefix_pages_open(index, os.fsencode(args.prefix_pages))
            if not pages: raise RuntimeError('Cannot open prefix-page checksums')
            values = (C.c_uint64 * 3)()
            if lib.sc_prefix_pages_info(pages, values): raise RuntimeError('Cannot inspect page sidecar')
            page_info = dict(zip(('pages', 'resident_bytes', 'file_bytes'), map(int, values)))
        pages_opening = time.perf_counter() - start; after_open = resources()
        evict = [os.open(p, os.O_RDONLY) for p in [args.base, args.data / 'prefix.bin', args.data / 'suffix.bin', cat_path, *columns_paths]]
        raw_fds = {k: os.open(p, os.O_RDONLY) for k, p in raw_paths.items()}
        kinds = {f['name']: f['kind'] for f in manifest['fields']}
        with target.open('x') as stream:
            for qi in selected:
                spec = cases[ci]['predicates'][qi]
                q = np.ascontiguousarray(truth['queries'][qi], 'f4')
                cats = spec['categories']; flat = [v for c in cats for v in c['values']]
                cp = (C.c_void_p * len(cats))(*([cat] * len(cats)))
                cv = (C.c_uint32 * len(flat))(*flat); cl = (C.c_uint32 * len(cats))(*(len(c['values']) for c in cats))
                rp = (RangePredicate * len(spec['ranges']))(*(predicate(ranges[c['field']], kinds[c['field']], c['condition']) for c in spec['ranges']))
                found, scores = np.empty(10, 'u4'), np.empty(10, 'f4'); stats, metadata = Stats(), CategoryStats()
                for fd in evict: os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
                physical_before = physical_bytes(); cpu_before = resource.getrusage(resource.RUSAGE_SELF)
                start = time.perf_counter()
                count = lib.sc_query_where(index, q.ctypes.data, args.probes, args.pool, args.rerank,
                    cp, cv, cl, len(cats), rp, len(rp), found.ctypes.data, scores.ctypes.data,
                    C.byref(stats), C.byref(metadata), pages)
                ms = (time.perf_counter() - start) * 1000
                cpu_after = resource.getrusage(resource.RUSAGE_SELF); read_bytes = physical_bytes() - physical_before
                if count != 10 or len(set(map(int, found))) != 10 or not np.isfinite(scores).all():
                    raise RuntimeError(f'Invalid search result: {count}')
                cols, validity = {}, {}
                for key, fd in raw_fds.items():
                    name, role = key; dt = 'u1' if role == 'validity_path' else ('<u4' if name == '2' else next(f['dtype'] for f in manifest['fields'] if f['name'] == name))
                    width = np.dtype(dt).itemsize; data = b''.join(os.pread(fd, width, int(doc) * width) for doc in found)
                    if len(data) != width * len(found): raise RuntimeError('Truncated returned metadata')
                    array = np.frombuffer(data, dt)
                    if role == 'validity_path': validity[name] = array.astype(bool)
                    else: cols[name] = array
                    os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
                for field in manifest['fields']: validity.setdefault(field['name'], np.ones(len(found), bool))
                if not predicate_mask(spec, cols, validity).all(): raise RuntimeError('Returned document violates predicate')
                gt = truth['ids'][ci, qi, :10]
                row = dict(query=int(truth['query_ids'][qi]), case=args.case, split=args.split, mode=args.mode,
                    probes=args.probes, pool=args.pool, rerank=args.rerank, ids=found.tolist(), scores=scores.tolist(),
                    recall=len(set(map(int, found)) & set(map(int, gt))) / 10, global_match_count=int(truth['match_counts'][ci, qi]),
                    ms=ms, user_cpu_ms=(cpu_after.ru_utime-cpu_before.ru_utime)*1000,
                    system_cpu_ms=(cpu_after.ru_stime-cpu_before.ru_stime)*1000, physical_read_bytes=read_bytes,
                    stats={k: getattr(stats, k) for k, _ in stats._fields_}, categories={k: getattr(metadata, k) for k, _ in metadata._fields_})
                stream.write(json.dumps(row) + '\n'); rows.append(row)
                if len(rows) % 16 == 0:
                    stream.flush(); save(args.output / ('progress-' + args.name + '.json'), dict(done=len(rows), total=len(selected)))
        after_query = resources()
    finally:
        for fd in evict + list(raw_fds.values()): os.close(fd)
        if pages: lib.sc_prefix_pages_close(pages)
        for column in ranges.values(): lib.sc_range_close(column)
        if cat: lib.sc_category_close(cat)
        lib.sc_close(index)
    if (identity(inputs(args)) != manifest['source'] or identity(raw_paths.values()) != raw_before
            or identity([cat_path, *columns_paths]) != metadata_source): raise RuntimeError('Source mutated during queries')
    if sha256(args.library) != library_hash or any(sha256(args.output / k) != v for k, v in hashes.items()):
        raise RuntimeError('Manifest or library changed')
    if pages_hash is not None and sha256(args.prefix_pages) != pages_hash: raise RuntimeError('Page sidecar changed')
    after_close = resources(); events = dict(x.split() for x in after_close['memory.events'].splitlines())
    if int(events['oom']) or int(events['oom_kill']): raise RuntimeError('OOM during queries')
    result = dict(queries=len(rows), recall=float(np.mean([r['recall'] for r in rows])),
        p50_ms=float(np.median([r['ms'] for r in rows])), p95_ms=float(np.percentile([r['ms'] for r in rows], 95)))
    exclusive_json(target.with_suffix('.json'), dict(configuration=configuration(args), results=result,
        library_sha256=library_hash, manifest_sha256=hashes, source=manifest['source'], raw_source=raw_before,
        columns_source=metadata_source, source_unchanged=True, prefix_pages_sha256=pages_hash,
        prefix_pages_info=page_info, range_infos=descriptors, opening_seconds=opening,
        metadata_opening_seconds=metadata_opening, prefix_pages_opening_seconds=pages_opening,
        before_open=before_open, after_open=after_open, after_query=after_query, after_close=after_close,
        affinity=sorted(os.sched_getaffinity(0)), environment={k: v for k, v in os.environ.items()
            if k.startswith(('FISSIONDB_CATEGORY_', 'FISSIONDB_RANGE_')) or k in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS')},
        notes=['Native search timing only; eviction, API predicate encoding, and returned-value checks excluded.',
               'Both range fields and category 2 are open for every case.',
               'Same historical panel; exact GT computed independently over all source vectors.']))
    save(args.output / ('progress-' + args.name + '.json'), dict(complete=True, searches=len(rows)))
    print(json.dumps(result), flush=True)


def summarize(directory, names):
    """Verify dense/paged raw outputs against the frozen exhaustive range GT."""
    directory = Path(directory)
    with np.load(directory / 'truth.npz', allow_pickle=False) as z: truth = {k: z[k] for k in z.files}
    cases = json.loads((directory / 'cases.json').read_text())['cases']; case_index = {v['name']: i for i, v in enumerate(cases)}
    qi_by_id = {int(v): i for i, v in enumerate(truth['query_ids'])}
    hashes = {n: sha256(directory / n) for n in ('fields.json', 'cases.json', 'truth.json', 'truth.npz')}
    failures, reports, all_rows, common, groups, page_hash = [], {}, [], None, {}, None
    if len(names) != len(set(names)): failures.append('Duplicate run names')
    for name in names:
        report = json.loads((directory / (name + '.json')).read_text()); reports[name] = report
        cfg = report['configuration']; raw = [json.loads(x) for x in (directory / (name + '.jsonl')).read_text().splitlines()]
        frozen = (report['source'], report['raw_source'], report['columns_source'], report['manifest_sha256'], report['library_sha256'],
                  cfg['cpu'], cfg['order_seed'], report['environment'])
        if common is None: common = frozen
        if frozen != common or not report['source_unchanged'] or report['manifest_sha256'] != hashes:
            failures.append(name + ': provenance differs')
        if report['affinity'] != [cfg['cpu']]: failures.append(name + ': wrong affinity')
        if cfg['mode'] == 'paged':
            if page_hash is None: page_hash = report['prefix_pages_sha256']
            if not page_hash or report['prefix_pages_sha256'] != page_hash:
                failures.append(name + ': prefix pages changed')
        elif report['prefix_pages_sha256'] is not None:
            failures.append(name + ': dense unexpectedly uses prefix pages')
        for stage in ('before_open', 'after_open', 'after_query', 'after_close'):
            memory = report[stage]; events = dict(x.split() for x in memory['memory.events'].splitlines())
            if (not 990000000 <= int(memory['memory.max']) <= 1000000000 or memory['memory.swap.max'] != '0'
                    or int(memory['memory.peak']) > int(memory['memory.max']) or int(events['oom']) or int(events['oom_kill'])):
                failures.append(name + ': invalid memory/OOM')
        selected = np.flatnonzero(truth['partitions'] == cfg['split'])
        if cfg['count'] is not None: selected = selected[:cfg['count']]
        expected = {int(truth['query_ids'][i]) for i in selected}
        if len(raw) != len(expected) or {r['query'] for r in raw} != expected:
            failures.append(name + ': wrong query panel')
        import random
        order = selected.tolist(); random.Random(cfg['order_seed']).shuffle(order)
        if [r['query'] for r in raw] != [int(truth['query_ids'][i]) for i in order]:
            failures.append(name + ': changed query order')
        for row in raw:
            if any(row[k] != cfg[k] for k in ('case', 'mode', 'split', 'probes', 'pool', 'rerank')):
                failures.append(name + ': row settings differ')
            if row['query'] not in qi_by_id or row['case'] not in case_index:
                failures.append(name + ': unknown query/case'); continue
            ci, qi = case_index[row['case']], qi_by_id[row['query']]
            gt = truth['ids'][ci, qi, :10]
            if row['recall'] != len(set(row['ids']) & set(map(int, gt))) / 10:
                failures.append(name + ': recall differs from exhaustive GT')
            if row['global_match_count'] != int(truth['match_counts'][ci, qi]):
                failures.append(name + ': global predicate count differs')
            if len(row['ids']) != 10 or len(set(row['ids'])) != 10 or len(row['scores']) != 10 or not np.isfinite(row['scores']).all():
                failures.append(name + ': invalid IDs/scores')
            if not np.isfinite(row['ms']) or row['ms'] <= 0 or any(not np.isfinite(row[k]) or row[k] < 0 for k in ('user_cpu_ms', 'system_cpu_ms', 'physical_read_bytes')):
                failures.append(name + ': invalid timing/IO')
            if row['stats']['stage1_scored'] != row['categories']['matched_assignments']:
                failures.append(name + ': admitted candidates differ')
            row = dict(row, run=name); all_rows.append(row)
            groups.setdefault((row['case'], row['split'], row['probes'], row['pool'], row['rerank'], row['mode']), []).append(row)
    def key(row): return (row['case'], row['split'], row['probes'], row['pool'], row['rerank'], row['query'])
    dense, repeats = {}, {}
    for row in all_rows:
        if row['mode'] == 'dense': dense.setdefault(key(row), row)
    comparisons = 0
    counters = ('stage1_scored', 'stage2_scored', 'stage2_reads', 'stage2_bytes', 'rerank_reads', 'rerank_bytes')
    for row in all_rows:
        reference = repeats.setdefault((row['mode'], *key(row)), row)
        if row['ids'] != reference['ids'] or row['scores'] != reference['scores'] or any(row['stats'][k] != reference['stats'][k] for k in counters + ('stage1_reads', 'stage1_bytes')):
            failures.append(row['run'] + ': repeat changed outputs/counts')
        if row['mode'] != 'paged': continue
        reference = dense.get(key(row))
        if reference is None: failures.append(row['run'] + ': missing exact-budget dense baseline'); continue
        comparisons += 1
        if row['ids'] != reference['ids'] or row['scores'] != reference['scores'] or any(row['stats'][k] != reference['stats'][k] for k in counters):
            failures.append(row['run'] + ': paged changed exact output/candidates/suffix IO')
    if not dense or not comparisons: failures.append('Need dense and paged comparison')
    tables = []
    for setting, panel in sorted(groups.items()):
        relevant = [reports[n] for n in sorted({r['run'] for r in panel})]
        baseline = groups.get((*setting[:-1], 'dense'), [])
        med = float(np.median([r['ms'] for r in panel])); base_med = float(np.median([r['ms'] for r in baseline])) if baseline else None
        tables.append(dict(case=setting[0], split=setting[1], probes=setting[2], pool=setting[3], rerank=setting[4], mode=setting[5],
            measurements=len(panel), distinct_queries=len({r['query'] for r in panel}), recall=float(np.mean([r['recall'] for r in panel])),
            p50_ms=med, p95_ms=float(np.percentile([r['ms'] for r in panel], 95)),
            median_reduction_percent=(1-med/base_med)*100 if base_med else None,
            mean_user_cpu_ms=float(np.mean([r['user_cpu_ms'] for r in panel])), mean_system_cpu_ms=float(np.mean([r['system_cpu_ms'] for r in panel])),
            mean_physical_read_bytes=float(np.mean([r['physical_read_bytes'] for r in panel])),
            mean_stats={k: float(np.mean([r['stats'][k] for r in panel])) for k in panel[0]['stats']},
            mean_categories={k: float(np.mean([r['categories'][k] for r in panel])) for k in panel[0]['categories']},
            rss_query_max=max(r['after_query']['rss_bytes'] for r in relevant), rss_peak_max=max(r['after_close']['maxrss_bytes'] for r in relevant),
            cgroup_peak_max=max(int(r['after_close']['memory.peak']) for r in relevant),
            runs=sorted({r['run'] for r in panel})))
    return dict(verified=not failures, failures=failures, comparisons=comparisons, searches=len(all_rows), results=tables,
        notes=['Recall is recomputed from exhaustive range GT, with no enforced minimum hiding failures.',
               'Exact equality covers final IDs/scores and exposed candidate counts; internal candidate IDs are not exposed.',
               'Historical query panel reused; not a new independent holdout.'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['values', 'truth', 'build', 'run', 'summary'])
    parser.add_argument('--source-study', type=Path, default=DEFAULT_SOURCE)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--base', type=Path, default=DEFAULT_BASE)
    parser.add_argument('--data', type=Path, default=DEFAULT_DATA)
    parser.add_argument('--block-rows', type=int)
    parser.add_argument('--backend', choices=['cpu', 'cuda'], default='cuda')
    parser.add_argument('--cases', nargs='+', choices=CASE_NAMES, default=list(CASE_NAMES))
    parser.add_argument('--library', type=Path)
    parser.add_argument('--prefix-pages', type=Path, default=DEFAULT_PAGES)
    parser.add_argument('--cpu', type=int, default=17)
    parser.add_argument('--name')
    parser.add_argument('--case', choices=CASE_NAMES)
    parser.add_argument('--mode', choices=['dense', 'paged'], default='dense')
    parser.add_argument('--probes', type=int, default=3072)
    parser.add_argument('--pool', type=int, default=4000)
    parser.add_argument('--rerank', type=int, default=400)
    parser.add_argument('--split', choices=['calibration', 'validation'], default='validation')
    parser.add_argument('--count', type=int)
    parser.add_argument('--order-seed', type=int, default=221126)
    parser.add_argument('--names', nargs='+')
    parser.add_argument('--report', type=Path)
    args = parser.parse_args()
    if args.block_rows is not None and args.block_rows < 1: parser.error('block rows must be positive')
    if not args.output.is_dir(): parser.error('Output directory must already exist')
    if args.action == 'summary':
        if not args.names or args.report is None: parser.error('summary requires --names and --report')
        result = summarize(args.output, args.names); exclusive_json(args.report, result)
        print(json.dumps(result, indent=2))
        raise SystemExit(0 if result['verified'] else 1)
    if args.action in ('build', 'run'):
        if args.library is None: parser.error('--library is required for native build/search')
        if args.cpu not in os.sched_getaffinity(0): parser.error('CPU unavailable')
        os.sched_setaffinity(0, {args.cpu})
    if args.action == 'run':
        if not args.name or Path(args.name).name != args.name or not args.case: parser.error('--name and --case are required')
        if args.probes < 1 or args.rerank < 10 or args.pool < 2 * args.rerank or (args.count is not None and args.count < 1):
            parser.error('Invalid search budget')
    with (args.output / (args.action + '.lock')).open('a+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        {'values': generate_values, 'truth': generate_truth, 'build': build_columns, 'run': query}[args.action](args)


if __name__ == '__main__':
    main()
