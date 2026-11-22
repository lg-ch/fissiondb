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
    if np.any(qnorm <= 0): raise ValueError('Zero query norm')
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['values', 'truth', 'build', 'run'])
    parser.add_argument('--source-study', type=Path, default=DEFAULT_SOURCE)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--base', type=Path, default=DEFAULT_BASE)
    parser.add_argument('--data', type=Path, default=DEFAULT_DATA)
    parser.add_argument('--block-rows', type=int)
    parser.add_argument('--backend', choices=['cpu', 'cuda'], default='cuda')
    parser.add_argument('--cases', nargs='+', choices=CASE_NAMES, default=list(CASE_NAMES))
    args = parser.parse_args()
    if args.block_rows is not None and args.block_rows < 1: parser.error('block rows must be positive')
    if not args.output.is_dir(): parser.error('Output directory must already exist')
    if args.action not in ('values', 'truth'): parser.error('Native build/search runner is being prepared separately')
    with (args.output / (args.action + '.lock')).open('a+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        (generate_values if args.action == 'values' else generate_truth)(args)


if __name__ == '__main__':
    main()
