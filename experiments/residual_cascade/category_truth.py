#!/usr/bin/env python3
"""Synthetic categorical values and exhaustive filtered cosine ground truth.

This is benchmark preparation, not timed retrieval. Values stay in sequential
files, and GT streams the original float16 corpus independently of the ANN index.
CUDA uses FP32 cuBLAS PEDANTIC (no TF32); the CPU reference uses float64. Both
resolve ties within their arithmetic by ascending document ID. Outputs are
exclusive: an interrupted run remains visible and must use a fresh destination.
"""
import os

os.environ.setdefault('OPENBLAS_NUM_THREADS', '1')
os.environ.setdefault('OMP_NUM_THREADS', '1')

import argparse
import ctypes as C
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import resource
import struct
import time

import numpy as np

SOURCE = Path('/root/mangrove-datasets/msmarco-e78737fe/base.f16bin')
WORKLOAD = Path('/root/mangrove-robust-calibration/workload.npz')
MASK64 = (1 << 64) - 1
DOC_DOMAIN = 0x83A7B92016D34F51
QUERY_DOMAIN = 0xC6A4A7935BD1E995
MISSING_DOMAIN = 0xD1B54A32D192ED03
MISSING = np.uint32(0xFFFFFFFF)


def splitmix64(values):
    """Unsigned integer arithmetic; independent of block size and platform."""
    v = np.asarray(values, dtype=np.uint64)
    with np.errstate(over='ignore'):
        v = v + np.uint64(0x9E3779B97F4A7C15)
        v = (v ^ (v >> np.uint64(30))) * np.uint64(0xBF58476D1CE4E5B9)
        v = (v ^ (v >> np.uint64(27))) * np.uint64(0x94D049BB133111EB)
    return v ^ (v >> np.uint64(31))


def field_seed(cardinality):
    return int(splitmix64(np.array([cardinality ^ DOC_DOMAIN], dtype=np.uint64))[0])


def category_values(ids, cardinality, seed, missing_per_million=0):
    if not 1 <= cardinality <= 1_000_000 or not 0 <= missing_per_million <= 1_000_000:
        raise ValueError('Invalid cardinality or missing fraction')
    ids = np.asarray(ids, dtype=np.uint64)
    values = (splitmix64(ids ^ np.uint64(seed)) % np.uint64(cardinality)).astype('<u4')
    if missing_per_million:
        absent = splitmix64(ids ^ np.uint64(seed ^ MISSING_DOMAIN)) % np.uint64(1_000_000)
        values[absent < missing_per_million] = MISSING
    return values


def snapshot(path):
    path = Path(path)
    st = path.stat()
    return dict(path=str(path.resolve()), size=st.st_size, device=st.st_dev,
                inode=st.st_ino, mtime_ns=st.st_mtime_ns)


def base_shape(path):
    with Path(path).open('rb') as f:
        data = f.read(8)
    if len(data) != 8:
        raise ValueError('Truncated base header')
    n, d = struct.unpack('<II', data)
    if not n or not d or Path(path).stat().st_size != 8 + n * d * 2:
        raise ValueError('Invalid base shape or file size')
    return n, d


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda: f.read(8 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def exclusive_json(path, value):
    with Path(path).open('x') as f:
        json.dump(value, f, indent=2, allow_nan=False)
        f.write('\n')
        f.flush()
        os.fsync(f.fileno())


def resources():
    result = dict(maxrss_bytes=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024)
    status = Path('/proc/self/status').read_text()
    result['rss_bytes'] = int(status.split('VmRSS:')[1].split()[0]) * 1024
    cg = Path('/sys/fs/cgroup') / Path('/proc/self/cgroup').read_text().strip().split('::')[-1].lstrip('/')
    for name in ('memory.current', 'memory.peak', 'memory.max', 'memory.swap.max', 'memory.events'):
        p = cg / name
        if p.exists():
            result[name] = p.read_text().strip()
    return result


def emit(output, phase, **data):
    data = dict(phase=phase, **data)
    target = Path(output) / (phase + '-progress.json')
    temporary = target.with_suffix('.tmp')
    temporary.write_text(json.dumps(data, indent=2, allow_nan=False) + '\n')
    temporary.replace(target)
    print(json.dumps(data, allow_nan=False), flush=True)


def generate_values(base, output, cardinalities=(2, 100, 10000), *, block_rows=1 << 20,
                    missing_per_million=0):
    base, output = Path(base), Path(output)
    n, d = base_shape(base)
    cardinalities = list(cardinalities)
    if (block_rows < 1 or not cardinalities or len(set(cardinalities)) != len(cardinalities)
            or any(not 1 <= c <= 1_000_000 for c in cardinalities)
            or not 0 <= missing_per_million <= 1_000_000):
        raise ValueError('Invalid value-generation parameters')
    output.mkdir(parents=True, exist_ok=True)
    before = snapshot(base)
    exclusive_json(output / 'values-started.json', dict(source=before, cardinalities=cardinalities))
    fields = []
    began = time.monotonic()
    for cardinality in cardinalities:
        path = output / f'field-{cardinality}.u32'
        seed, digest = field_seed(cardinality), hashlib.sha256()
        counts = np.zeros(cardinality + 1, np.uint64)
        with path.open('xb', buffering=0) as f:
            for start in range(0, n, block_rows):
                size = min(block_rows, n - start)
                values = category_values(np.arange(start, start + size, dtype=np.uint64),
                                         cardinality, seed, missing_per_million)
                raw = values.tobytes()
                if f.write(raw) != len(raw):
                    raise OSError('Short value write')
                digest.update(raw)
                count_codes = np.where(values == MISSING, cardinality, values)
                counts += np.bincount(count_codes.astype(np.int64), minlength=cardinality + 1).astype(np.uint64)
                if (start // block_rows) % 32 == 0:
                    os.fdatasync(f.fileno())
                    os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
                    emit(output, 'values', cardinality=cardinality, rows=start + size, total=n)
            os.fsync(f.fileno())
            os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        fields.append(dict(cardinality=cardinality, seed=seed, path=path.name,
                           sha256=digest.hexdigest(), bytes=path.stat().st_size,
                           missing_per_million=missing_per_million, missing_count=int(counts[-1]),
                           minimum_nonmissing_count=int(counts[:-1].min()),
                           maximum_nonmissing_count=int(counts[:-1].max())))
    if snapshot(base) != before:
        raise RuntimeError('Source changed during value generation')
    result = dict(format_version=1, N=n, D=d, source=before, fields=fields,
                  seconds=time.monotonic() - began, resources=resources(),
                  semantics='Independent field-seeded SplitMix64(document_id) modulo cardinality; UINT32_MAX is missing.')
    exclusive_json(output / 'fields.json', result)
    emit(output, 'values', complete=True, seconds=result['seconds'], rows=n)
    return result


def make_predicates(fields, query_ids, combinations=True):
    """Flat predicate values are grouped in each case's field order."""
    qids = np.asarray(query_ids, dtype=np.uint64)
    if qids.ndim != 1:
        raise ValueError('Query IDs must be one-dimensional')
    lookup = {f['cardinality']: f for f in fields}
    if len(lookup) != len(fields):
        raise ValueError('Duplicate field cardinality')
    cases = [dict(name=f'eq-{c}', fields=[c]) for c in lookup]
    if combinations:
        if 100 in lookup:
            cases.append(dict(name='in-100-2', fields=[100]))
        if 2 in lookup and 100 in lookup:
            cases.append(dict(name='and-2-100', fields=[2, 100]))
    values = np.full((len(cases), len(qids), 4), MISSING, dtype=np.uint32)
    lengths = np.zeros((len(cases), len(qids), 2), dtype=np.uint32)
    for ci, case in enumerate(cases):
        offset = 0
        for fi, cardinality in enumerate(case['fields']):
            seed = lookup[cardinality]['seed'] ^ QUERY_DOMAIN
            target = (splitmix64(qids ^ np.uint64(seed)) % cardinality).astype(np.uint32)
            values[ci, :, offset] = target
            size = 2 if case['name'] == 'in-100-2' else 1
            if size == 2:
                values[ci, :, offset + 1] = (target + 1) % cardinality
            lengths[ci, :, fi] = size
            offset += size
    return cases, values, lengths


def predicate_mask(case, flat_values, lengths, columns):
    first = case['fields'][0]
    result = np.ones(len(columns[first]), dtype=bool)
    offset = 0
    for fi, cardinality in enumerate(case['fields']):
        count = int(lengths[fi])
        wanted = flat_values[offset:offset + count]
        if len(wanted) != count:
            raise ValueError('Invalid predicate lengths')
        allowed = np.zeros(len(result), dtype=bool)
        for value in wanted:
            if int(value) < cardinality:
                allowed |= columns[cardinality] == value
        result &= allowed
        offset += count
    return result


def merge_topk(old_ids, old_scores, new_ids, new_scores, top_k):
    """Exact score-order selection, including stable ties at the partition edge."""
    ids = np.concatenate((old_ids, new_ids))
    scores = np.concatenate((old_scores, new_scores))
    if len(scores) > top_k:
        threshold = np.partition(scores, len(scores) - top_k)[len(scores) - top_k]
        take = scores >= threshold
        scores, ids = scores[take], ids[take]
    order = np.lexsort((ids, -scores))[:top_k]
    return ids[order], scores[order]


class CudaPedantic:
    """Small explicit cuBLAS binding; no framework and no hidden TF32 policy."""
    def __init__(self, queries, block_rows, dimension):
        self.cuda = C.CDLL('/usr/local/cuda/lib64/libcudart.so')
        self.blas = C.CDLL('/usr/local/cuda/lib64/libcublas.so')
        self.cuda.cudaMalloc.argtypes = [C.POINTER(C.c_void_p), C.c_size_t]
        self.cuda.cudaMemcpy.argtypes = [C.c_void_p, C.c_void_p, C.c_size_t, C.c_int]
        self.cuda.cudaFree.argtypes = [C.c_void_p]
        self.blas.cublasCreate_v2.argtypes = [C.POINTER(C.c_void_p)]
        self.blas.cublasDestroy_v2.argtypes = [C.c_void_p]
        self.blas.cublasSetMathMode.argtypes = [C.c_void_p, C.c_int]
        self.blas.cublasGetMathMode.argtypes = [C.c_void_p, C.POINTER(C.c_int)]
        self.blas.cublasSgemm_v2.argtypes = [C.c_void_p, C.c_int, C.c_int, C.c_int, C.c_int,
            C.c_int, C.POINTER(C.c_float), C.c_void_p, C.c_int, C.c_void_p, C.c_int,
            C.POINTER(C.c_float), C.c_void_p, C.c_int]
        self.handle, self.pointers = C.c_void_p(), []
        self.queries = np.ascontiguousarray(queries, dtype=np.float32)
        self.nq, self.dimension = len(queries), dimension
        try:
            self.ok(self.blas.cublasCreate_v2(C.byref(self.handle)))
            self.ok(self.blas.cublasSetMathMode(self.handle, 2))
            mode = C.c_int()
            self.ok(self.blas.cublasGetMathMode(self.handle, C.byref(mode)))
            if mode.value != 2:
                raise RuntimeError('cuBLAS did not retain PEDANTIC mode')
            self.gx = self.alloc(block_rows * dimension * 4)
            self.gq = self.alloc(self.queries.nbytes)
            self.gs = self.alloc(block_rows * len(queries) * 4)
            self.ok(self.cuda.cudaMemcpy(self.gq, self.queries.ctypes.data, self.queries.nbytes, 1))
        except BaseException:
            self.close()
            raise

    @staticmethod
    def ok(code):
        if code:
            raise RuntimeError(f'CUDA/cuBLAS returned error {code}')

    def alloc(self, size):
        pointer = C.c_void_p()
        self.ok(self.cuda.cudaMalloc(C.byref(pointer), size))
        self.pointers.append(pointer)
        return pointer

    def score(self, vectors):
        x = np.ascontiguousarray(vectors, dtype=np.float32)
        n, d = x.shape
        if d != self.dimension:
            raise ValueError('GPU input dimension mismatch')
        scores = np.empty((self.nq, n), dtype=np.float32)
        alpha, beta = C.c_float(1), C.c_float(0)
        self.ok(self.cuda.cudaMemcpy(self.gx, x.ctypes.data, x.nbytes, 1))
        self.ok(self.blas.cublasSgemm_v2(self.handle, 1, 0, n, self.nq, d,
                    C.byref(alpha), self.gx, d, self.gq, d, C.byref(beta), self.gs, n))
        self.ok(self.cuda.cudaMemcpy(scores.ctypes.data, self.gs, scores.nbytes, 2))
        return scores

    def close(self):
        for pointer in self.pointers:
            self.cuda.cudaFree(pointer)
        self.pointers = []
        if self.handle:
            self.blas.cublasDestroy_v2(self.handle)
            self.handle = C.c_void_p()


def exhaustive_filtered(base, queries, fields_directory, fields, cases,
                        predicate_values, predicate_lengths, *, block_rows=32768,
                        top_k=10, backend='cuda', progress=None):
    """Scan every source row, with predicates read from the actual value files."""
    base, fields_directory = Path(base), Path(fields_directory)
    n, dimension = base_shape(base)
    qraw = np.asarray(queries)
    if (qraw.ndim != 2 or qraw.shape[1] != dimension or len(qraw) == 0 or not cases
            or block_rows < 1 or top_k < 1 or not np.isfinite(qraw).all()
            or backend not in ('cpu', 'cuda')):
        raise ValueError('Invalid exhaustive reference parameters')
    dtype = np.float32 if backend == 'cuda' else np.float64
    q = qraw.astype(dtype)
    norms = np.linalg.norm(q, axis=1, keepdims=True)
    if np.any(norms <= 0) or not np.isfinite(norms).all():
        raise ValueError('Invalid query norm')
    q /= norms
    nc, nq = len(cases), len(q)
    if predicate_values.shape[:2] != (nc, nq) or predicate_lengths.shape[:2] != (nc, nq):
        raise ValueError('Predicate dimensions differ from cases/queries')
    best_ids = np.full((nc, nq, top_k), MISSING, np.uint32)
    best_scores = np.full((nc, nq, top_k), -np.inf, dtype)
    match_counts = np.zeros((nc, nq), np.uint64)
    before = snapshot(base)
    value_before = {f['cardinality']: snapshot(fields_directory / f['path']) for f in fields}
    digest = hashlib.sha256()
    value_hashes = {f['cardinality']: hashlib.sha256() for f in fields}
    by_cardinality = {f['cardinality']: f for f in fields}
    gpu = CudaPedantic(q, block_rows, dimension) if backend == 'cuda' else None
    max_error = 0.0
    began = time.monotonic()
    try:
        with ExitStack() as stack:
            stream = stack.enter_context(base.open('rb', buffering=0))
            header = stream.read(8)
            digest.update(header)
            columns = {c: stack.enter_context((fields_directory / f['path']).open('rb', buffering=0))
                       for c, f in by_cardinality.items()}
            for c in columns:
                if value_before[c]['size'] != n * 4:
                    raise ValueError('Category values length differs from base')
            for start in range(0, n, block_rows):
                size = min(block_rows, n - start)
                raw = stream.read(size * dimension * 2)
                if len(raw) != size * dimension * 2:
                    raise ValueError('Truncated source vectors')
                digest.update(raw)
                raw_vectors = np.frombuffer(raw, '<f2').reshape(size, dimension)
                x = raw_vectors.astype(dtype)
                norms = np.linalg.norm(x, axis=1, keepdims=True)
                if not np.isfinite(norms).all() or np.any(norms <= 0):
                    raise ValueError('Invalid corpus vector norm')
                x /= norms
                scores = gpu.score(x) if gpu else q @ x.T
                if start == 0 or (start // block_rows) % 256 == 0:
                    q64 = qraw[:8].astype(np.float64)
                    q64 /= np.linalg.norm(q64, axis=1, keepdims=True)
                    x64 = raw_vectors[:128].astype(np.float64)
                    x64 /= np.linalg.norm(x64, axis=1, keepdims=True)
                    error = float(np.max(np.abs(scores[:8, :128] - q64 @ x64.T)))
                    max_error = max(max_error, error)
                    if error > 2e-6:
                        raise RuntimeError(f'GPU/CPU cosine sanity check failed: {error}')
                values = {}
                for c, f in columns.items():
                    value_raw = f.read(size * 4)
                    if len(value_raw) != size * 4:
                        raise ValueError('Truncated category values')
                    value_hashes[c].update(value_raw)
                    values[c] = np.frombuffer(value_raw, '<u4')
                    if np.any((values[c] != MISSING) & (values[c] >= c)):
                        raise ValueError('Out-of-range category code')
                for ci, case in enumerate(cases):
                    for qi in range(nq):
                        mask = predicate_mask(case, predicate_values[ci, qi],
                                              predicate_lengths[ci, qi], values)
                        positions = np.flatnonzero(mask)
                        match_counts[ci, qi] += len(positions)
                        if len(positions):
                            ids, chosen_scores = merge_topk(best_ids[ci, qi], best_scores[ci, qi],
                                (positions + start).astype(np.uint32), scores[qi, positions], top_k)
                            best_ids[ci, qi] = ids
                            best_scores[ci, qi] = chosen_scores
                if (start // block_rows) % 16 == 0 or start + size == n:
                    os.posix_fadvise(stream.fileno(), 0, 8 + (start + size) * dimension * 2,
                                     os.POSIX_FADV_DONTNEED)
                    for f in columns.values():
                        os.posix_fadvise(f.fileno(), 0, (start + size) * 4, os.POSIX_FADV_DONTNEED)
                    if progress:
                        progress(rows=start + size, total=n, seconds=time.monotonic() - began)
    finally:
        if gpu:
            gpu.close()
    if snapshot(base) != before:
        raise RuntimeError('Source changed during exhaustive scan')
    for f in fields:
        c = f['cardinality']
        if snapshot(fields_directory / f['path']) != value_before[c]:
            raise RuntimeError('Category file changed during exhaustive scan')
        if value_hashes[c].hexdigest() != f['sha256']:
            raise RuntimeError('Category file SHA256 differs from manifest')
    protocol = dict(backend=backend, rows=n, dimension=dimension, queries=nq, cases=nc,
                    seconds=time.monotonic() - began, source=before, source_sha256=digest.hexdigest(),
                    value_sha256={str(c): h.hexdigest() for c, h in value_hashes.items()},
                    source_unchanged=True, max_cosine_error_vs_float64=max_error,
                    math='FP32 cuBLAS PEDANTIC, TF32 disabled' if gpu else 'CPU float64 cosine',
                    ties='Ascending document ID within reference precision',
                    caveat='Exhaustive GT in stated floating-point precision; no ANN candidate set.',
                    resources=resources())
    return best_ids, best_scores, match_counts, protocol


def generate_truth(base, workload, output, *, calibration=16, validation=64,
                   combinations=True, block_rows=32768, backend='cuda'):
    base, workload, output = Path(base), Path(workload), Path(output)
    if calibration < 0 or validation < 0 or calibration + validation == 0:
        raise ValueError('Invalid query counts')
    fields_manifest = json.loads((output / 'fields.json').read_text())
    if fields_manifest['source'] != snapshot(base):
        raise ValueError('Metadata belongs to a different source snapshot')
    fields = fields_manifest['fields']
    workload_before, workload_hash = snapshot(workload), sha256(workload)
    with np.load(workload, allow_pickle=False) as z:
        selected = []
        for split, count in (('calibration', calibration), ('validation', validation)):
            rows = np.flatnonzero(z['partitions'] == split)[:count]
            if len(rows) != count:
                raise ValueError('Insufficient workload queries in requested partition')
            selected.extend(rows.tolist())
        query_ids = np.asarray(selected, dtype=np.uint32)
        queries = np.asarray(z['queries'][query_ids], dtype=np.float32)
        partitions = z['partitions'][query_ids]
        unfiltered_ids = z['ids'][query_ids, :10].astype(np.uint32)
    cases, values, lengths = make_predicates(fields, query_ids, combinations)
    exclusive_json(output / 'truth-started.json', dict(source=snapshot(base), workload=workload_before,
                    backend=backend, calibration=calibration, validation=validation))
    exclusive_json(output / 'cases.json', dict(format_version=1, cases=cases,
                  predicate_layout='Flat values in case.fields order; use first len(fields) lengths.',
                  fields=[dict(cardinality=f['cardinality'], path=f['path'], seed=f['seed']) for f in fields]))
    ids, scores, counts, report = exhaustive_filtered(base, queries, output, fields, cases, values, lengths,
        block_rows=block_rows, backend=backend,
        progress=lambda **kw: emit(output, 'truth', **kw))
    if snapshot(workload) != workload_before or sha256(workload) != workload_hash:
        raise RuntimeError('Workload changed while computing truth')
    report.update(workload=workload_before, workload_sha256=workload_hash,
                  calibration_queries=calibration, validation_queries=validation,
                  block_rows=block_rows, query_ids=query_ids.tolist(),
                  cases=cases, fields=fields, minimum_match_count=int(counts.min()),
                  unfiltered_truth='Copied from source workload; not recomputed in this run.')
    with (output / 'truth.npz').open('xb') as f:
        np.savez(f, queries=queries, query_ids=query_ids, partitions=partitions,
                 ids=ids, scores=scores, match_counts=counts, predicate_values=values,
                 predicate_lengths=lengths, unfiltered_ids=unfiltered_ids)
        f.flush()
        os.fsync(f.fileno())
    report['truth_sha256'] = sha256(output / 'truth.npz')
    exclusive_json(output / 'truth.json', report)
    emit(output, 'truth', complete=True, rows=report['rows'], seconds=report['seconds'],
         max_cosine_error_vs_float64=report['max_cosine_error_vs_float64'])
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('values', 'truth'))
    parser.add_argument('--base', type=Path, default=SOURCE)
    parser.add_argument('--workload', type=Path, default=WORKLOAD)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--cardinalities', type=int, nargs='+', default=[2, 100, 10000])
    parser.add_argument('--missing-per-million', type=int, default=0)
    parser.add_argument('--block-rows', type=int)
    parser.add_argument('--calibration', type=int, default=16)
    parser.add_argument('--validation', type=int, default=64)
    parser.add_argument('--backend', choices=('cuda', 'cpu'), default='cuda')
    parser.add_argument('--combinations', action='store_true')
    args = parser.parse_args()
    if args.action == 'values':
        generate_values(args.base, args.output, args.cardinalities,
                        block_rows=args.block_rows or (1 << 20),
                        missing_per_million=args.missing_per_million)
    else:
        generate_truth(args.base, args.workload, args.output, calibration=args.calibration,
                       validation=args.validation, combinations=args.combinations,
                       block_rows=args.block_rows or 32768, backend=args.backend)


if __name__ == '__main__':
    main()
