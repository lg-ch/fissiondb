#!/usr/bin/env python3
"""One fixed NVMe pass. Must be launched explicitly in its own 4GB cgroup."""
import argparse
import ctypes as C
import json
import os
from pathlib import Path
import sys
import time

import numpy as np

from common import (CACHE_BUDGET, CACHE_FIELDS, FUSION_SCRATCH_CAP, FUSION_FIELDS, CONTEXT_MEMORY, MASK_FIELDS, NPROBE, ORDER, RUN_PASS_INDICES, COMPARISON, PROFILE_FIELDS, RERANK, ROOT,
                    ORDERED_RANK_FIELDS, ORDERED_RANK_PATH, ORDERED_RANK_MAX_SHARED_BYTES,
                    CPU_AFFINITY, CPU_QUOTA_PERCENT, RANK_THREADS, RANK_THREADS_API, RANK_PARALLEL_FIELDS,
                    rank_parallel_summary, validate_rank_parallel,
                    USB_PROOF, baseline, helpers, hist, limits, panel, parity, read, require, save, score_bits,
                    sha, usb_rows, verify_binding, verify_sources, filter_novelty, novelty_summary, profile_summary, cache_summary, validate_cache,
                    fusion_summary, validate_fusion, require_a7_configuration,
                    ordered_rank_summary, validate_ordered_rank, require_measured_ordered_rank, evict_before_open)


class Diagnostics:
    def __init__(self, library, candidate):
        self.mask = getattr(library, 'anchor_query_experimental_frozen_filter_stats', None)
        self.profile = getattr(library, 'anchor_query_experimental_filter_profile', None)
        require(self.mask is not None, 'Exact frozen-mask API is required')
        require(self.profile is not None, 'Profile API is required on both A and B')
        self.cache_set = getattr(library, 'anchor_index_experimental_filter_cache', None)
        self.cache_stats = getattr(library, 'anchor_query_experimental_filter_cache_stats', None)
        self.fusion_stats = getattr(library, 'anchor_query_experimental_filter_fusion_stats', None)
        self.ordered_rank_set = getattr(library, 'anchor_index_experimental_ordered_rank', None)
        self.ordered_rank_stats = getattr(library, 'anchor_query_experimental_ordered_rank_stats', None)
        self.rank_threads_set = getattr(library,RANK_THREADS_API,None)
        self.rank_threads_get = getattr(library,'anchor_index_experimental_ordered_rank_threads_get',None)
        self.rank_parallel_stats = getattr(library,'anchor_query_experimental_ordered_rank_parallel_stats',None)
        require((self.cache_set is not None) == candidate and (self.cache_stats is not None) == candidate,
                'Cache API must exist on B only')
        require((self.fusion_stats is not None) == candidate, 'Fusion API must exist on candidate B only')
        require((self.ordered_rank_set is not None) == candidate and (self.ordered_rank_stats is not None) == candidate,
                'Ordered-rank API must exist on candidate B only')
        require(all(f is not None for f in (self.rank_threads_set,self.rank_threads_get,self.rank_parallel_stats))==candidate,
                'Rank-parallel APIs must exist on a7 only')
        if self.rank_threads_set is not None:
            self.rank_threads_set.argtypes=[C.c_void_p,C.c_int];self.rank_threads_set.restype=C.c_int
            self.rank_threads_get.argtypes=[C.c_void_p];self.rank_threads_get.restype=C.c_int
        if self.cache_set is not None:
            self.cache_set.argtypes = [C.c_void_p, C.c_uint64]; self.cache_set.restype = C.c_int
            self.cache_stats.argtypes = [C.c_void_p, C.POINTER(C.c_uint64)]; self.cache_stats.restype = C.c_int
        if self.ordered_rank_set is not None:
            self.ordered_rank_set.argtypes = [C.c_void_p, C.c_char_p, C.c_uint64]; self.ordered_rank_set.restype = C.c_int
        for fn in (self.mask, self.profile, self.fusion_stats, self.ordered_rank_stats,self.rank_parallel_stats):
            if fn is not None:
                fn.argtypes = [C.c_void_p, C.POINTER(C.c_uint64)]; fn.restype = C.c_int

    def configure_cache(self, index):
        if self.cache_set is not None:
            require(self.cache_set(index._handle, CACHE_BUDGET) == 0, 'Cannot configure the fixed 256MiB posting cache')

    def configure_ordered_rank(self, index, specification):
        require(self.ordered_rank_set is not None, 'Ordered-rank loader unavailable')
        require(specification['path'] == str(ORDERED_RANK_PATH) and
                specification['max_shared_bytes'] == ORDERED_RANK_MAX_SHARED_BYTES, 'Ordered-rank loading contract differs')
        require(self.ordered_rank_set(index._handle, os.fsencode(specification['path']),
                                     specification['max_shared_bytes']) == 0, 'Cannot load the sealed ordered-rank sidecar')

    def cache_value(self, query):
        if self.cache_stats is None:
            return None
        value = (C.c_uint64 * len(CACHE_FIELDS))()
        require(self.cache_stats(query._handle, value) == 0, 'Cache diagnostics failed')
        return dict(zip(CACHE_FIELDS, map(int, value)))

    def configure_rank_threads(self,index):
        require(self.rank_threads_set(index._handle,RANK_THREADS)==0 and
                self.rank_threads_get(index._handle)==RANK_THREADS, 'Cannot configure exactly four rank threads')

    def rank_parallel_value(self,query):
        value=(C.c_uint64*len(RANK_PARALLEL_FIELDS))()
        require(self.rank_parallel_stats(query._handle,value)==0,'Rank-parallel diagnostics failed')
        result=dict(zip(RANK_PARALLEL_FIELDS,map(int,value)));validate_rank_parallel(result)
        return result

    def mask_value(self, query):
        value = (C.c_uint64 * len(MASK_FIELDS))()
        require(self.mask(query._handle, value) == 0, 'Mask diagnostics failed')
        return dict(zip(MASK_FIELDS, map(int, value)))

    def fusion_value(self, query):
        if self.fusion_stats is None:
            return None
        value = (C.c_uint64 * len(FUSION_FIELDS))()
        require(self.fusion_stats(query._handle, value) == 0, 'Fusion diagnostics failed')
        return dict(zip(FUSION_FIELDS, map(int, value)))

    def ordered_rank_value(self, query):
        if self.ordered_rank_stats is None:
            return None
        value = (C.c_uint64 * len(ORDERED_RANK_FIELDS))()
        require(self.ordered_rank_stats(query._handle, value) == 0, 'Ordered-rank diagnostics failed')
        return dict(zip(ORDERED_RANK_FIELDS, map(int, value)))

    def profile_value(self, query):
        if self.profile is None:
            return None
        value = (C.c_uint64 * len(PROFILE_FIELDS))()
        require(self.profile(query._handle, value) == 0, 'Filter profile diagnostics failed')
        result = dict(zip(PROFILE_FIELDS, map(int, value)))
        require(result['version'] == 1, 'Unknown native profile version')
        return result


def perform(proof, pass_index, output):
    proof, output = Path(proof).absolute(), Path(output).absolute()
    require(pass_index in RUN_PASS_INDICES, 'Only B bank indices 1 and 2 may run')
    require_a7_configuration()
    contract = read(proof / 'contract.json'); binding = read(proof / 'binding.json')
    require(contract['status'] == 'prepared' and contract['comparison'] == COMPARISON and
            contract['run_pass_indices'] == list(RUN_PASS_INDICES) and contract['order'] == list(ORDER) and contract['nprobe'] == NPROBE and
            contract['rerank'] == RERANK and contract['warmup_positions'] == list(range(16)) and
            contract['validation_positions'] == list(range(64, 128)) and
            contract['filter_cache_budget_bytes'] == {'old':0,'new':CACHE_BUDGET} and
            contract['filter_fusion_scratch_cap_bytes'] == {'old':0,'new':FUSION_SCRATCH_CAP} and
            contract['filter_fusion_fields'] == list(FUSION_FIELDS) and contract['context_memory_bytes'] == CONTEXT_MEMORY and
            contract['ordered_rank']['path'] == str(ORDERED_RANK_PATH) and
            contract['ordered_rank']['max_shared_bytes'] == ORDERED_RANK_MAX_SHARED_BYTES and
            contract['ordered_rank']['stats_fields'] == list(ORDERED_RANK_FIELDS) and
            contract['cpu_affinity']==list(CPU_AFFINITY) and contract['cpu_quota_percent']==CPU_QUOTA_PERCENT and
            contract['rank_threads']==RANK_THREADS and contract['threads']==contract['residual_threads']==1 and
            contract['rank_parallel_fields']==list(RANK_PARALLEL_FIELDS), 'Fixed comparison contract changed')
    require(os.environ.get('OMP_DYNAMIC')=='FALSE' and os.environ.get('OMP_THREAD_LIMIT')=='4', 'Rank OpenMP environment differs')
    baseline(); verify_sources(contract); verify_binding(binding)
    helper = helpers(); admission = limits(helper, search=True)
    label = 'new'; library = contract['libraries'][label]
    require(os.environ.get('FISSIONDB_ANCHOR_LIBRARY') == library['path'], 'Worker library override differs')
    require(not output.exists(), 'Pass output must be new; never overwrite/replay an incomplete attempt')
    output.mkdir(parents=True)
    selected = contract['banks'][pass_index]
    require(selected['pass_index'] == pass_index and selected['variant'] == label, 'B bank differs')
    preparation = selected['runtime']
    save(output / 'pass-contract.json', dict(pass_index=pass_index, variant=label, preparation_sha256=sha(proof / 'contract.json'),
        binding_sha256=sha(proof / 'binding.json'), native_library=library, runtime=preparation, ordered_rank=contract['ordered_rank'],
        affinity=sorted(os.sched_getaffinity(0)), initial_memory=admission, started_ns=time.time_ns()))
    cases, vectors, truth, eligible = panel(); reference = usb_rows()
    all_rows, measured, summary = [], [], None
    index = None; error = None; terminal_error = None; open_seconds = None
    opening = dict(index_open_seconds=None, ordered_rank_load_seconds=None, total_seconds=None,
                   outside_served_timer=True, included_in_measurement_cgroup=True)
    try:
        # Native library import is deliberately after source and environment admission.
        eviction = evict_before_open(helper, preparation, output, contract['ordered_rank'])
        sys.path.insert(0, str(ROOT / 'scripts'))
        from fissiondb import AnchorIndex
        from fissiondb.anchors import _lib
        require(Path(_lib._name).resolve(strict=True) == Path(library['path']).resolve(strict=True), 'Imported native library differs')
        diagnostics = Diagnostics(_lib, label == 'new')
        start = time.perf_counter()
        index = AnchorIndex(preparation['index'], preparation['base'], residual_dir=preparation['residual'],
                            live_dir=preparation['live'], ordered_fields={'published_at': 'timestamp'}, auto_pack_bytes=0)
        open_seconds = time.perf_counter() - start
        opening['index_open_seconds'] = open_seconds
        diagnostics.configure_cache(index)
        load_start = time.perf_counter()
        diagnostics.configure_ordered_rank(index, contract['ordered_rank'])
        diagnostics.configure_rank_threads(index)
        opening['ordered_rank_load_seconds'] = time.perf_counter() - load_start
        opening['total_seconds'] = time.perf_counter() - start
        save(output / 'opening.json', opening)
        require(index.count == 1_000_000_000 and index.dim == 96 and index.anchor_count == 524288, 'Opened corpus differs')
        with (output / 'queries.jsonl').open('x') as raw, index.context(nprobe=NPROBE, rerank=RERANK,
                threads=1, memory_bytes=CONTEXT_MEMORY) as query:
            query.residual_io(direct=True)
            seen_filters = {}
            def search(position, phase):
                novelty = filter_novelty(cases[position]['where'], phase, seen_filters)
                before = diagnostics.mask_value(query)
                began = time.perf_counter()
                ids, scores, stats = query.search(vectors[position], where=cases[position]['where'], top_k=10)
                served_ms = (time.perf_counter() - began) * 1000
                # All diagnostics, parity checks and serialization are outside served latency.
                after = diagnostics.mask_value(query); profile = diagnostics.profile_value(query)
                cache = diagnostics.cache_value(query); validate_cache(cache, profile, label == 'new')
                fusion = diagnostics.fusion_value(query); validate_fusion(fusion, label == 'new')
                ordered_rank = diagnostics.ordered_rank_value(query); validate_ordered_rank(ordered_rank, label == 'new')
                rank_parallel=diagnostics.rank_parallel_value(query)
                require(after['owned_bytes'] == after['required_bytes'] > 0 and after['budget_fallback_filtered_queries'] == 0,
                        'Exact-mask allocation unexpectedly fell back')
                require(after['mask_queries'] == before['mask_queries'] + 1 and after['build_ns'] >= before['build_ns'], 'Invalid mask counter delta')
                ids, scores = helper.validate_hits(ids, scores, stats, cases[position], eligible[position], NPROBE)
                row = dict(pass_index=pass_index, variant=label, phase=phase, position=position, query_id=cases[position]['query_id'],
                           ids=ids, scores=scores, score_bits=score_bits(scores), served_ms=served_ms,
                           recall=len(set(ids) & set(map(int, truth[position]))) / 10, stats=stats,
                           mask=after, mask_build_ns_delta=after['build_ns'] - before['build_ns'], filter_profile=profile,
                           filter_novelty=novelty, filter_cache=cache, filter_fusion=fusion, ordered_rank=ordered_rank,rank_parallel=rank_parallel)
                parity(row, reference[row['query_id']])
                all_rows.append(row)
                if phase == 'validation':
                    measured.append(row)
                raw.write(json.dumps(row, allow_nan=False) + '\n'); raw.flush(); os.fsync(raw.fileno())
            for position in range(16):
                search(position, 'warmup')
            validation_start = time.perf_counter()
            for position in range(64, 128):
                search(position, 'validation')
            validation_seconds = time.perf_counter() - validation_start
        summary = dict(validation_queries=64, warmup_queries=16, recall=float(np.mean([r['recall'] for r in measured])),
                       served_ms=hist(r['served_ms'] for r in measured), open_seconds=open_seconds, opening=opening,
                       pre_open_eviction_seconds=eviction['elapsed_seconds'], cache_regime='16 fixed warmups, then retained validation',
                       closed_loop=dict(requests=64, elapsed_seconds=validation_seconds, qps=64 / validation_seconds,
                                        includes='Sequential searches, diagnostics, parity/filter checks, JSON/flush/fsync',
                                        excludes='Eviction, index opening, ordered-rank loading/verification, context creation, warmups, score audit and closure'),
                       mask_build_ms=hist(r['mask_build_ns_delta'] / 1e6 for r in measured),
                       filter_profile=profile_summary(measured), filter_cache=cache_summary(measured),
                       filter_fusion=fusion_summary(measured), ordered_rank=ordered_rank_summary(measured),
                       rank_parallel=rank_parallel_summary(measured),
                       validation_filter_novelty=novelty_summary(measured),
                       all_phase_filter_novelty=novelty_summary(all_rows),
                       filter_novelty_note='Actual canonical-predicate history; first predicate occurrence may share cached postings with earlier filters')
        summary['recall_target_met'] = summary['recall'] >= .98
        summary['p95_target_met'] = summary['served_ms']['p95'] <= 400
        # Preserve these aggregates even if a later identity/memory gate fails.
        save(output / 'served-summary.json', summary)
        require_measured_ordered_rank(summary['ordered_rank'])
        summary['score_max_absolute_error'] = helper.score_audit(Path(preparation['base']), vectors, cases, all_rows)
        save(output / 'score-audit.json', dict(max_absolute_error=summary['score_max_absolute_error'], rows=len(all_rows),
                                             outside_served_timer=True))
    except BaseException as exc:
        error = exc
    finally:
        try:
            if index is not None:
                index.close()
            verify_sources(contract); verify_binding(binding); limits(helper, search=True)
        except BaseException as exc:
            terminal_error = exc
            if error is None:
                error = exc
        memory = helper.memory()
        save(output / 'terminal-memory.json', memory)
        result = dict(status='failed' if error else 'complete', pass_index=pass_index, variant=label,
                      error=repr(error) if error else None, terminal_error=repr(terminal_error) if terminal_error else None,
                      measured_summary=summary, opening=opening, validation_rows=len(measured), total_rows=len(all_rows),
                      usb_ids_score_bits_candidates_filters_identical=error is None, memory=memory,
                      memory_includes_open_hashes_eviction_audit_close=True, completed_ns=time.time_ns(),
                      source_contract_sha256=sha(proof / 'contract.json'), binding_sha256=sha(proof / 'binding.json'))
        save(output / 'report.json', result)
    if error is not None:
        raise error
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--proof', type=Path, required=True)
    parser.add_argument('--pass-index', type=int, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(perform(args.proof, args.pass_index, args.output), allow_nan=False))
