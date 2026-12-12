#!/usr/bin/env python3
"""Exhaustive filtered native-normalized dense GT, outside search timings.

Gather only the two already certified eligible sets (about 1.12M of 113M).
GPU FP32 PEDANTIC scores every eligible row. Retain the best 257, rescore them
in float64 using native-normalized FP32 rows, and certify top100 against the
largest omitted FP32 score plus a conservative standard dot-error bound.
No source vector, index, journal or previous evidence is modified.
"""
import argparse
from contextlib import ExitStack
import ctypes as C
import hashlib
import importlib.util
import json
import math
import mmap
import os
from pathlib import Path
import struct
import sys
import time

import numpy as np

WORK = Path(__file__).resolve().parent
ROOT = WORK.parents[1]
sys.path.insert(0, str(ROOT / 'experiments/residual_cascade'))
from category_truth import CudaPedantic
from build_base_tags import identity, json_new, memory, progress

LIBRARY = WORK / 'native/libfissiondb_anchor-base-tags.so'
NORM_LIBRARY = WORK / 'native_truth_norm.so'
KEEP = 257
TOP_K = 100


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class Normalizer:
    def __init__(self):
        self.library = C.CDLL(str(NORM_LIBRARY))
        self.library.normalize_rows.argtypes = [C.c_void_p, C.c_int, C.c_int, C.c_int]
        self.library.normalize_rows.restype = C.c_int

    def __call__(self, values, *, query=False):
        out = np.array(values, dtype=np.float32, order='C', copy=True)
        if out.ndim != 2 or self.library.normalize_rows(out.ctypes.data, *out.shape, int(query)):
            raise ValueError('Invalid normalization input')
        return out


def top_batch(scores, ids, k=KEEP):
    """Top k per row, deterministic by descending score then ascending ID."""
    chosen_ids, chosen_scores = [], []
    for row in scores:
        if len(row) <= k:
            positions = np.arange(len(row))
        else:
            cutoff = np.partition(row, len(row)-k)[len(row)-k]
            above = np.flatnonzero(row > cutoff)
            equal = np.flatnonzero(row == cutoff)
            # IDs are sorted in source blocks; this resolves cutoff ties exactly.
            positions = np.concatenate((above, equal[:k-len(above)]))
        order = np.lexsort((ids[positions], -row[positions]))
        positions = positions[order]
        chosen_ids.append(ids[positions]); chosen_scores.append(row[positions])
    return np.asarray(chosen_ids, dtype=np.uint32), np.asarray(chosen_scores)


def merge(best_ids, best_scores, ids, scores, k=KEEP):
    if best_ids is None:
        return ids, scores
    all_ids = np.concatenate((best_ids, ids), axis=1)
    all_scores = np.concatenate((best_scores, scores), axis=1)
    for i in range(len(all_ids)):
        order = np.lexsort((all_ids[i], -all_scores[i]))[:k]
        all_ids[i, :len(order)] = all_ids[i, order]
        all_scores[i, :len(order)] = all_scores[i, order]
    return all_ids[:, :k].copy(), all_scores[:, :k].copy()


class Gather:
    def __init__(self, base):
        self.stream = Path(base).open('rb', buffering=0)
        self.n, self.d = struct.unpack('<II', self.stream.read(8))
        self.mapping = mmap.mmap(self.stream.fileno(), 0, access=mmap.ACCESS_READ)
        self.mapping.madvise(mmap.MADV_RANDOM)
        self.array = np.ndarray((self.n, self.d), '<f2', buffer=self.mapping, offset=8)
        self.rows_read = 0

    def read(self, ids):
        ids = np.asarray(ids)
        assert ids.ndim == 1 and np.all(ids >= 0) and np.all(ids < self.n)
        raw = self.array[ids].copy()
        self.rows_read += len(ids)
        self.mapping.madvise(mmap.MADV_DONTNEED)
        # Drop only the read-only region covering this bounded gather, outside timing.
        if len(ids):
            first, last = int(ids.min()), int(ids.max())
            os.posix_fadvise(self.stream.fileno(), 8+first*self.d*2,
                            (last-first+1)*self.d*2, os.POSIX_FADV_DONTNEED)
        return raw

    def close(self):
        del self.array
        self.mapping.close()
        self.stream.close()


def native_normalization_check(config, normalizer, gather, ids):
    """Read-only C handle, without live overlay, to check the helper bit-for-bit."""
    lib = C.CDLL(str(LIBRARY))
    lib.anchor_index_open.argtypes = [C.c_char_p, C.c_char_p, C.c_int]
    lib.anchor_index_open.restype = C.c_void_p
    lib.anchor_index_close.argtypes = [C.c_void_p]
    lib.anchor_index_vector.argtypes = [C.c_void_p, C.c_uint32, C.c_void_p]
    lib.anchor_index_vector.restype = C.c_int
    handle = lib.anchor_index_open(config['index'].encode(), config['base'].encode(), 1)
    if not handle:
        raise RuntimeError('Cannot open read-only native source for normalization check')
    try:
        expected = normalizer(gather.read(ids))
        result = np.empty_like(expected)
        for row, doc in enumerate(ids):
            if lib.anchor_index_vector(handle, int(doc), result[row].ctypes.data):
                raise RuntimeError('Native normalization sample read failed')
        if not np.array_equal(expected, result):
            raise AssertionError('Helper does not reproduce the frozen native row normalization bit-for-bit')
        return dict(documents=list(map(int, ids)), bitwise_equal=True,
                    max_component_difference=float(np.max(np.abs(expected-result))))
    finally:
        lib.anchor_index_close(handle)


def run(output, block_rows=8192):
    output = Path(output)
    output.mkdir(exist_ok=False)
    config_path = WORK / 'config.json'
    config = json.loads(config_path.read_text())
    # Keep the original raw-dot reference only for its immutable query panel.
    old_root = Path('/home/chatelet/fission-hybrid113m-20261129/truth')
    old_report = json.loads((old_root / 'dense-truth.json').read_text())
    fields = json.loads((old_root / 'fields.json').read_text())
    case_manifest = json.loads((old_root / 'cases.json').read_text())
    for name in ('panel.json', 'fields.json', 'cases.json', 'dense-truth.npz'):
        if sha(old_root / name) != old_report['hashes'][name]:
            raise ValueError('Historical query/predicate source SHA mismatch')
    with np.load(old_root / 'dense-truth.npz', allow_pickle=False) as z:
        queries = z['queries'].copy(); query_ids = z['query_ids'].copy(); splits = z['splits'].copy()
    assert queries.shape == (80, 1024) and sum(splits == 'calibration') == 16 and sum(splits == 'validation') == 64
    cases = case_manifest['cases'][0]['queries']
    assert [row['query_id'] for row in cases] == list(query_ids)
    sources = [Path(config['base']), old_root / 'cases.json', old_root / 'dense-truth.npz',
               Path(fields['columns']['bench_group2']['path']), Path(fields['columns']['published_at']['path']),
               Path(fields['columns']['published_at']['presence_path'])]
    for source in sources:
        recorded = old_report.get('source', {}).get(str(source))
        if recorded and any(identity(source)[key] != value for key, value in recorded.items()):
            raise ValueError('Historical source identity changed: '+str(source))
    source_before = {str(p): identity(p) for p in sources}
    code = [Path(__file__), WORK/'native_truth_norm.c', NORM_LIBRARY, LIBRARY,
            ROOT/'src/anchor.c', ROOT/'src/anchor_residual.inc',
            ROOT/'experiments/residual_cascade/category_truth.py']
    code_hashes = {str(p): sha(p) for p in code}
    initial_memory = memory()
    assert int(initial_memory['memory.max']) <= 8_000_000_000
    assert initial_memory['memory.swap.max'] == '0'
    json_new(output/'started.json', dict(sources=source_before, code_sha256=code_hashes,
        block_rows=block_rows, kept=KEEP, top_k=TOP_K, memory=initial_memory,
        notes=['Preparation only, no served latency.', 'No BM25. Only certified eligible vector rows gathered.']))
    started = time.monotonic()
    normalizer = Normalizer()
    q = normalizer(queries, query=True)
    q64 = q.astype(np.float64)
    mathematical_q = queries.astype(np.float64)
    mathematical_q /= np.linalg.norm(mathematical_q, axis=1, keepdims=True)
    gather = Gather(config['base'])
    assert gather.n == config['corpus_count'] and gather.d == config['dim'] == 1024
    ids_out = np.empty((1,80,TOP_K), dtype=np.uint32)
    scores_out = np.empty((1,80,TOP_K), dtype=np.float64)
    eligible_counts = np.zeros((1,80), dtype=np.uint64)
    sets_proof, certificates = [], []
    max_dot_error = max_cosine_error = max_normalization_error = 0.0
    categories = np.memmap(sources[3], dtype='<u4', mode='r', shape=(gather.n,))
    dates = np.memmap(sources[4], dtype='<i8', mode='r', shape=(gather.n,))
    presence = np.memmap(sources[5], dtype='u1', mode='r', shape=(gather.n,))
    try:
        first_predicate = case_manifest['predicates'][0]
        sample_ids = np.fromfile(old_root/first_predicate['eligible_file'], dtype='<u4')
        sample_ids = sample_ids[np.linspace(0,len(sample_ids)-1,32,dtype=int)]
        native_check = native_normalization_check(config, normalizer, gather, sample_ids)
        for predicate in case_manifest['predicates']:
            set_path = old_root / predicate['eligible_file']
            digest = sha(set_path)
            if digest != predicate['eligible_ids_sha256']:
                raise ValueError('Eligible ID list SHA mismatch')
            eligible = np.fromfile(set_path, '<u4')
            assert len(eligible) == predicate['eligible_count'] and np.all(eligible[1:] > eligible[:-1])
            assert np.all(eligible < gather.n)
            where = predicate['where']; cat_value = fields['columns']['bench_group2']['category_map'][where['bench_group2']]
            assert np.all(categories[eligible] == cat_value)
            assert np.all(presence[eligible] == 1)
            assert np.all(dates[eligible] >= where['published_at']['gte'])
            assert np.all(dates[eligible] < where['published_at']['lt'])
            selected = np.array([i for i, case in enumerate(cases) if case['id'] == predicate['id']])
            eligible_counts[0,selected] = len(eligible)
            gpu = CudaPedantic(q[selected], block_rows, gather.d)
            best_ids = best_scores = None
            maximum_row_norm = 0.0
            try:
                for first in range(0,len(eligible),block_rows):
                    block_ids = eligible[first:first+block_rows]
                    original = gather.read(block_ids)
                    unit = normalizer(original)
                    batch = gpu.score(unit)
                    assert np.isfinite(batch).all()
                    maximum_row_norm = max(maximum_row_norm, float(np.linalg.norm(unit.astype(np.float64),axis=1).max()))
                    candidate_ids, candidate_scores = top_batch(batch, block_ids)
                    best_ids, best_scores = merge(best_ids,best_scores,candidate_ids,candidate_scores)
                    if first == 0 or first//block_rows % 32 == 0:
                        exact_dot = q64[selected] @ unit[:32].astype(np.float64).T
                        error = float(np.max(np.abs(batch[:,:32]-exact_dot)))
                        max_dot_error = max(max_dot_error,error)
                        reference = original[:32].astype(np.float64)
                        reference /= np.linalg.norm(reference,axis=1,keepdims=True)
                        cosine = mathematical_q[selected] @ reference.T
                        max_cosine_error = max(max_cosine_error,float(np.max(np.abs(batch[:,:32]-cosine))))
                        max_normalization_error = max(max_normalization_error,float(np.max(np.abs(unit[:32]-reference))))
                        assert error < 2e-6 and max_cosine_error < 2e-6 and max_normalization_error < 2e-6
                    progress(output, stage='scan', predicate=predicate['id'], scored_rows=first+len(block_ids),
                             eligible_rows=len(eligible), elapsed_seconds=time.monotonic()-started)
            finally:
                gpu.close()
            assert best_ids.shape == (len(selected), KEEP)
            # Dot error <= gamma_(2D+4) * ||q||2 * ||x||2. The factor 2D+4
            # covers separate FP32 multiply/add and alpha/beta GEMM operations;
            # PEDANTIC excludes reduced-precision products/TF32.
            unit_roundoff = 2.0**-24
            operations = 2*gather.d+4
            gamma = operations*unit_roundoff/(1-operations*unit_roundoff)
            for local, ordinal in enumerate(selected):
                kept_ids = best_ids[local]
                actual_rows = normalizer(gather.read(kept_ids))
                exact = q64[ordinal] @ actual_rows.astype(np.float64).T
                order = np.lexsort((kept_ids,-exact))
                ids_out[0,ordinal] = kept_ids[order[:TOP_K]]
                scores_out[0,ordinal] = exact[order[:TOP_K]]
                error_bound = gamma * float(np.linalg.norm(q64[ordinal])) * maximum_row_norm + 1e-30
                excluded_upper = float(best_scores[local,-1]) + error_bound
                certified_gap = float(exact[order[TOP_K-1]]) - excluded_upper
                if certified_gap <= 0:
                    raise RuntimeError('Cannot certify exhaustive top100 FP32 candidate coverage for query '+str(ordinal))
                certificates.append(dict(ordinal=int(ordinal), predicate=predicate['id'],
                    candidates_retained=KEEP, float32_dot_error_bound=error_bound,
                    omitted_score_upper_bound=excluded_upper, top100_score=float(exact[order[TOP_K-1]]),
                    coverage_margin=certified_gap, top10_boundary_gap=float(exact[order[9]]-exact[order[10]])))
            sets_proof.append(dict(predicate=predicate['id'], path=str(set_path), sha256=digest,
                rows=len(eligible), all_ids_sorted_unique_in_range=True, all_ids_match_raw_category_date=True,
                queries=list(map(int,selected)), maximum_normalized_row_l2=maximum_row_norm))
        assert len(certificates) == 80 and np.all(eligible_counts > 0)
        destination = output/'native-truth.npz'
        with destination.open('xb') as stream:
            np.savez(stream, ids=ids_out, scores=scores_out, eligible_counts=eligible_counts,
                query_ids=query_ids, splits=splits, case_ids=np.array(['cat_and_date']), queries=queries,
                normalized_queries=q, normalized_queries_float64=q64)
            stream.flush(); os.fsync(stream.fileno())
        assert {str(p):identity(p) for p in sources} == source_before
        assert {str(p):sha(p) for p in code} == code_hashes
        final_memory = memory()
        events = dict(line.split() for line in final_memory['memory.events'].splitlines())
        assert all(events[key] == '0' for key in ('oom','oom_kill','oom_group_kill'))
        assert final_memory['memory.swap.current'] == '0'
        report = dict(status='complete', documents=gather.n, dimension=gather.d, queries=80, top_k=TOP_K,
            truth=str(destination), truth_sha256=sha(destination), sources=source_before,
            sources_unchanged=True, code_sha256=code_hashes, code_unchanged=True,
            metric='float64 dot(native residual-query normalized FP32 query, native-normalized stored float16 row in FP32)',
            arithmetic='Exhaustive FP32 cuBLAS PEDANTIC, TF32 disabled; final native-normalized candidates rescored in float64 with certified omission bound',
            score_dtype='float64', normalized_queries_dtype='float32',
            live_oracle_requirement='Cast normalized_queries and actual stored live vectors to float64 before the dot product.',
            native_normalization_sample=native_check, eligible_sets=sets_proof, certificates=certificates,
            maximum_sampled_gpu_dot_error_vs_float64=max_dot_error,
            maximum_sampled_gpu_error_vs_mathematical_cosine_float64=max_cosine_error,
            maximum_sampled_native_normalization_component_error_vs_float64=max_normalization_error,
            vector_rows_gathered=gather.rows_read, source_vector_bytes_requested=gather.rows_read*gather.d*2,
            seconds=time.monotonic()-started, memory=final_memory,
            notes=['Preparation, never a search latency measurement.', 'No whole corpus copy or hash scan.',
                   'Native frozen-row normalization accumulates FP32; live insertion normalization accumulates FP64.',
                   'This replaces the incompatible historical raw-dot oracle only for the new native campaign.'])
        json_new(output/'report.json', report)
        print(json.dumps({key:report[key] for key in ('status','truth','truth_sha256','seconds','memory')},sort_keys=True),flush=True)
    except BaseException as exc:
        json_new(output/'failed.json',dict(error=repr(exc),seconds=time.monotonic()-started,memory=memory()))
        raise
    finally:
        gather.close()
        del categories,dates,presence


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--block-rows', type=int, default=8192)
    args = parser.parse_args()
    assert 257 <= args.block_rows <= 16384
    run(args.output,args.block_rows)
