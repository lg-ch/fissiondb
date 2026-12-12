#!/usr/bin/env python3
"""Continue the existing private 1B CRUD overlay; exact ordered-rank/cache/CRUD checks.

No corpus scan, payload copy, new hardlink, tuning, or latency qualification.
The immutable synthetic category/date oracle is reused. A floor-sum counts the
full 365-day predicate exactly without materializing a billion metadata rows.
Existing proof files and journal history are retained. Output must be new.
"""
import argparse
import ctypes as C
import hashlib
import json
import os
from pathlib import Path
import struct
import sys
import time

import numpy as np

ROOT = Path(__file__).resolve().parents[3]
HELPERS = ROOT / 'work/production-scale-20261206/billion'
sys.path.insert(0, str(HELPERS))
from oracle_filtered import metadata, DAY, EPOCH
from prepare import atomic, memory
from evaluate1b import resident_pages, reader_guard

EXPECTED_LIVE = Path('/home/chatelet/fission-production-scale-20261210/deep1b/crud-a2/live')
CACHE_FIELDS = ('version', 'budget_bytes', 'owned_bytes_after', 'hits', 'misses',
                'evictions', 'uncached_fallbacks', 'payload_bytes_read',
                'admitted_bytes', 'lookup_wait_ns', 'load_ns', 'lazy_union_ns')
WHERE = {'bench_group2': 'g0', 'published_at': {'gte': EPOCH, 'lt': EPOCH + 365 * DAY}}


def require(value, message):
    if not value:
        raise ValueError(message)


def floor_sum(n, modulus, multiplier, offset=0):
    """Sum floor((multiplier*i+offset)/modulus), i in [0,n), nonnegative ints."""
    require(n >= 0 and modulus > 0 and multiplier >= 0 and offset >= 0, 'Invalid floor-sum input')
    answer = 0
    while True:
        answer += (n - 1) * n * (multiplier // modulus) // 2
        multiplier %= modulus
        answer += n * (offset // modulus)
        offset %= modulus
        height = multiplier * n + offset
        if height < modulus:
            return answer
        n, offset, modulus, multiplier = height // modulus, height % modulus, multiplier, modulus


def base_cardinality(count):
    """metadata(): bit31(id*2654435761)==0 and id%11!=0; all365 dates."""
    def zero_bits(n, step):
        ones = floor_sum(n, 2**31, step) - 2 * floor_sum(n, 2**32, step)
        return n - ones
    multiples = (count + 10) // 11
    return zero_bits(count, 2654435761) - zero_bits(multiples, 11 * 2654435761)


def original_metadata(doc_id):
    category, dates, valid = metadata(doc_id, 1)
    result = {'bench_group2': 'g' + str(int(category[0]))}
    if valid[0]:
        result['published_at'] = int(dates[0])
    return result


def eligible(value):
    return bool(value is not None and value.get('bench_group2') == 'g0' and
                isinstance(value.get('published_at'), int) and
                EPOCH <= value['published_at'] < EPOCH + 365 * DAY)


def identity(path):
    path = Path(path)
    st = path.stat()
    return dict(path=str(path), device=st.st_dev, inode=st.st_ino, size=st.st_size,
                mtime_ns=st.st_mtime_ns, ctime_ns=st.st_ctime_ns, nlink=st.st_nlink)


def sha(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def private_files(live):
    result = {}
    for path in sorted(live.iterdir()):
        require(path.is_file() and not path.is_symlink(), 'Unexpected private live artifact')
        if path.name == 'base-tags.bin':
            continue
        require(path.stat().st_size <= 16 * 1024 * 1024, 'Private artifact too large for bounded admission hash')
        result[path.name] = dict(identity=identity(path), sha256=sha(path))
    return result


def resources(limit):
    value = memory()
    require(isinstance(value.get('memory.max'), int) and 0 < value['memory.max'] <= limit,
            'Actual total cgroup limit is required')
    require(value.get('memory.swap.max') == value.get('memory.swap.current') == 0, 'Swap enabled/used')
    require(all(value.get('memory.events', {}).get(k) == 0 for k in ('oom', 'oom_kill', 'oom_group_kill')),
            'OOM detected')
    require(set(os.sched_getaffinity(0)) == {5,6,7,8}, 'Four authorized fast cores required')
    return value


def normalized(vector):
    value = np.asarray(vector, dtype='f8')
    return value / np.linalg.norm(value)


def run(args):
    base, index_dir, residual, live, library = (p.resolve(strict=True) for p in
        (args.base, args.index, args.residual, args.live, args.library))
    require(live == EXPECTED_LIVE, 'Only the already private continued CRUD overlay is authorized')
    output = args.output.absolute()
    require(not output.exists() and not output.is_symlink(), 'Output already exists; no blind retry')
    require(not any(output.resolve().is_relative_to(p) for p in (index_dir, residual, live)),
            'Evidence must be outside source artifact directories')
    prior_path = args.prior_report.resolve(strict=True)
    require(prior_path == live.parent / 'report.json', 'Prior proof must belong to this overlay')
    prior = json.loads(prior_path.read_text())
    require(prior['status'] == 'pass' and prior['new_ids'] == 163 and
            prior['modified_base_ids'] == [17, 23] and prior['deleted_ids'] == [19, 1_000_000_000],
            'Unexpected continued-overlay history')
    with base.open('rb') as stream:
        count, dimensions = struct.unpack('<II', stream.read(8))
    require(count == 1_000_000_000 and dimensions == 96 and base.stat().st_size == 8 + count * dimensions * 2,
            'Unexpected immutable corpus shape')
    require(args.cache_bytes == 268_435_456 and args.nprobe == 2048 and args.rerank == 400 and
            args.memory_max == 4_000_000_000, 'Functional controls are fixed; no tuning')
    initial_memory = resources(args.memory_max)
    space = os.statvfs(live)
    require(space.f_bavail * space.f_frsize >= args.reserve_bytes + 1_048_576, 'Insufficient private mutation reserve')
    initial_files = private_files(live)
    require(set(initial_files) >= {'live.log', 'live.rows', 'ordered-fields.json', 'fission.config'},
            'Private overlay is incomplete')
    frozen = [base, residual / 'res512.bin', live / 'base-tags.bin', args.ordered_rank.resolve(strict=True)]
    immutable = {str(p): identity(p) for p in frozen}
    small = [library, prior_path, Path(__file__), HELPERS / 'oracle_filtered.py',
             live / 'ordered-fields.json', index_dir / 'meta.txt', index_dir / 'anchors.bin',
             index_dir / 'offs.bin', index_dir / 'scale.bin', residual / 'residual.meta']
    small_sha = {str(p): sha(p) for p in small}
    output.mkdir(parents=True, exist_ok=False)
    contract = dict(status='running',scope=__doc__,started_ns=time.time_ns(),count=count,dimensions=dimensions,
        live=str(live),library=str(library),immutable_identity=immutable,small_sha256=small_sha,
        initial_private_files=initial_files,initial_memory=initial_memory,where=WHERE,
        memory_max=args.memory_max,cache_bytes=args.cache_bytes,nprobe=args.nprobe,rerank=args.rerank,
        context_memory_bytes=2_500_000_000,rank_threads=4,ann_threads=1,cpu_affinity=[5,6,7,8],ordered_rank_path=str(args.ordered_rank),ordered_rank_identity=identity(args.ordered_rank),new_hardlinks=0,large_payload_copies=0,
        prior_stats=prior['stats_after_reopen'],mutable_base_ids=[31,37],new_ids=1,
        oracle='Exact O(logN) category bit floor-sum, missing-date exclusion, explicit prior/new CRUD deltas')
    atomic(output / 'contract.json', contract)
    os.environ['FISSIONDB_ANCHOR_LIBRARY'] = str(library)
    sys.path.insert(0, str(ROOT / 'scripts'))
    from fissiondb import AnchorIndex
    lib = C.CDLL(str(library))
    configure = lib.anchor_index_experimental_filter_cache
    configure.argtypes = [C.c_void_p, C.c_uint64]
    configure.restype = C.c_int
    counters = lib.anchor_query_experimental_filter_cache_stats
    counters.argtypes = [C.c_void_p, C.POINTER(C.c_uint64)]
    counters.restype = C.c_int
    attach_rank = lib.anchor_index_experimental_ordered_rank
    attach_rank.argtypes = [C.c_void_p, C.c_char_p, C.c_uint64]
    attach_rank.restype = C.c_int
    rank_stats = lib.anchor_query_experimental_ordered_rank_stats
    rank_stats.argtypes = [C.c_void_p, C.POINTER(C.c_uint64)]
    rank_stats.restype = C.c_int
    set_threads=lib.anchor_index_experimental_ordered_rank_threads
    set_threads.argtypes=[C.c_void_p,C.c_int];set_threads.restype=C.c_int
    get_threads=lib.anchor_index_experimental_ordered_rank_threads_get
    get_threads.argtypes=[C.c_void_p];get_threads.restype=C.c_int
    parallel_stats=lib.anchor_query_experimental_ordered_rank_parallel_stats
    parallel_stats.argtypes=[C.c_void_p,C.POINTER(C.c_uint64)];parallel_stats.restype=C.c_int
    rank_attached = False
    sequence, checks, handle, query = 0, [], None, None
    current = {31: original_metadata(31), 37: original_metadata(37)}
    # Prior base23 lost its date/category; base17/19 were categoryg1 already.
    initial_cardinality = base_cardinality(count) - int(eligible(original_metadata(23)))
    expected_cardinality = initial_cardinality
    marker = 'filter_cache_crud_' + str(time.time_ns())
    deleted = {19, 1_000_000_000}
    old_replaced = {17, 23}

    def record(event, **details):
        nonlocal sequence
        row = dict(sequence=sequence, time_ns=time.time_ns(), event=event, **details)
        with (output / 'operations.jsonl').open('a') as stream:
            stream.write(json.dumps(row, allow_nan=False) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        sequence += 1

    def opened():
        nonlocal rank_attached
        rank_attached = False
        return AnchorIndex(index_dir, base, residual_dir=residual, live_dir=live,
            ordered_fields={'published_at':'timestamp'}, fission_cell_capacity=64,
            fission_max_cells=300000, auto_pack_bytes=0, auto_compact_bytes=0)

    def context(budget):
        nonlocal rank_attached
        if budget and not rank_attached:
            require(attach_rank(handle._handle, os.fsencode(args.ordered_rank), 1_500_000_000) == 0,
                    'Cannot attach verified ordered-rank sidecar before context')
            require(set_threads(handle._handle,4)==0 and get_threads(handle._handle)==4,'Four rank threads not configured')
            rank_attached = True
        require(configure(handle._handle, budget) == 0, 'Cannot configure the native filter cache at rest')
        result = handle.context(nprobe=args.nprobe, rerank=args.rerank, threads=1, memory_bytes=2_500_000_000)
        result.residual_io(direct=True)
        return result

    def checked_search(label, vector, allowed=None):
        ids, scores, stats = query.search(vector, where=WHERE, top_k=10, allowed_ids=allowed)
        result = list(map(int, ids))
        require(len(result) == len(set(result)) and np.isfinite(scores).all(), label + ': invalid hits')
        require(all(a >= b for a,b in zip(scores,scores[1:])), label + ': scores not sorted')
        wanted = expected_cardinality if allowed is None else sum(eligible(current.get(i)) and i not in deleted for i in allowed)
        require(stats['snapshot']['filter_cardinality'] == wanted, label + ': exact cardinality differs')
        require(stats['snapshot']['count'] == handle.count and stats['snapshot']['deleted_count'] == handle.deleted_count,
                label + ': snapshot differs from quiescent state')
        if allowed is not None:
            require(set(result) == {i for i in allowed if eligible(current.get(i)) and i not in deleted},
                    label + ': exact targeted filtered IDs differ')
        else:
            require(len(result) == 10, label + ': broad search returned fewer than10')
        for hit, score in zip(result, scores):
            require(hit not in deleted and hit not in old_replaced, label + ': deleted or prior replaced ID leaked')
            value = current.get(hit, original_metadata(hit) if hit < count else None)
            require(eligible(value), label + ': category/date predicate violation')
            expected = float(np.dot(normalized(handle.get_vector(hit)), normalized(vector)))
            require(abs(expected - float(score)) <= 2e-6, label + ': score mismatches current vector')
        raw = (C.c_uint64 * 12)()
        require(counters(query._handle, raw) == 0 and raw[0] == 1, 'Missing native cache counters v1')
        cache = dict(zip(CACHE_FIELDS, map(int, raw)))
        require(cache['owned_bytes_after'] <= cache['budget_bytes'], 'Cache exceeded its declared ownership cap')
        rank_raw = (C.c_uint64 * 12)()
        require(rank_stats(query._handle, rank_raw) == 0 and rank_raw[0] == 1, 'Missing rank stats v1')
        rank = dict(zip(('version','shared_bytes','eligible_groups','accelerated_groups','fallback_groups',
                        'blocks_scanned','plane_bytes_touched','compile_ns','evaluate_ns',
                        'predicate_cardinality','open_verify_ns','intervals_before_merge'),map(int,rank_raw)))
        parallel_raw=(C.c_uint64*4)()
        require(parallel_stats(query._handle,parallel_raw)==0 and parallel_raw[0]==1,'Missing parallel stats')
        parallel=dict(zip(('version','configured_threads','actual_max_threads','blocks_evaluated'),map(int,parallel_raw)))
        if rank_attached:
            require(parallel['configured_threads']==parallel['actual_max_threads']==4,'Four-thread filter not exercised')
            require(rank['accelerated_groups'] > 0 and rank['shared_bytes'] > 0, 'Rank path was not exercised')
        check = dict(check=label,allowed_ids=allowed,ids=result,scores=list(map(float,scores)),native=stats,cache=cache,ordered_rank=rank,parallel_rank=parallel)
        checks.append(check)
        record('check', **check)
        return dict(ids=result,score_bits=np.asarray(scores,dtype='<f4').tobytes().hex(),
                    entries=stats['entries'],cardinality=stats['snapshot']['filter_cardinality']), cache

    def verify_stage(label, vector):
        checked_search(label + ': broad predicate', vector)
        checked_search(label + ': exact target IDs', vector, sorted(current))

    def transition(operation, doc_id, value, action):
        nonlocal expected_cardinality
        before = eligible(current.get(doc_id)) and doc_id not in deleted
        record('intent', operation=operation,id=doc_id,metadata=value)
        action()
        if operation == 'delete':
            deleted.add(doc_id)
        current[doc_id] = value
        after = eligible(value) and doc_id not in deleted
        expected_cardinality += int(after) - int(before)
        record('ack',operation=operation,id=doc_id,metadata=value,expected_cardinality=expected_cardinality,
               journal_bytes=handle.stats()['journal_bytes'])

    try:
        # Reclaim only this new immutable map before opening so its resident
        # pages are charged to this fresh functional-test cgroup, not the builder.
        rank_path=args.ordered_rank.resolve(strict=True)
        admission=dict(readers=reader_guard([rank_path]),before=resident_pages(rank_path))
        with rank_path.open('rb',buffering=0) as f:
            os.fsync(f.fileno())
            os.posix_fadvise(f.fileno(),0,0,os.POSIX_FADV_DONTNEED)
        admission['after']=resident_pages(rank_path)
        atomic(output/'ordered-rank-cache-admission.json',admission)
        require(admission['after']['resident_pages']==0,'Sidecar not fully evicted before functional opening')
        handle = opened()
        initial = handle.stats()
        for key in ('allocated_count','deleted_count','idempotency_records'):
            require(initial[key] == prior['stats_after_reopen'][key], 'Continued history changed: ' + key)
        require(initial['allocated_count'] == count + 163 and initial['fission']['splits'] >= 6,
                'Expected prior allocation/split history missing')
        # Targeted source reads only; immutable vectors are never opened writable.
        vectors = {}
        with base.open('rb', buffering=0) as stream:
            for doc_id in (31,37,101,103):
                stream.seek(8 + doc_id * dimensions * 2)
                raw = stream.read(dimensions * 2)
                require(len(raw) == dimensions * 2, 'Truncated targeted source row')
                vectors[doc_id] = np.frombuffer(raw, '<f2').astype('f4')
        for doc_id in (31,37):
            require(np.max(np.abs(normalized(handle.get_vector(doc_id)) - normalized(vectors[doc_id]))) < 2e-6,
                    'Fresh base target vector was already modified')
        query = context(0)
        baseline, disabled = checked_search('baseline cache disabled', vectors[31])
        require(disabled['budget_bytes'] == disabled['owned_bytes_after'] == 0, 'Baseline cache was enabled')
        checked_search('baseline exact targets', vectors[31], [31,37])
        query.close(); query = None
        query = context(args.cache_bytes)
        first, cold = checked_search('cache first occurrence', vectors[31])
        second, warm = checked_search('cache warm before any new mutation', vectors[31])
        require(first == second == baseline, 'Cache altered IDs/scorebits/candidates/cardinality')
        require(cold['misses'] > 0 and warm['hits'] > 0 and warm['budget_bytes'] == args.cache_bytes,
                'Cache miss/hit paths were not both exercised')
        transition('set_metadata',31,{},lambda:handle.set_metadata(31,{}))
        verify_stage('base metadata cleared after warm cache',vectors[31])
        restored = original_metadata(31)
        transition('set_metadata',31,restored,lambda:handle.set_metadata(31,restored))
        verify_stage('base metadata restored through live overlay',vectors[31])
        replacement = -vectors[101]
        moved = {'bench_group2':'g0','published_at':EPOCH + 12 * DAY}
        transition('update',37,moved,lambda:handle.update(37,replacement,moved))
        require(np.max(np.abs(normalized(handle.get_vector(37)) - normalized(replacement))) < 2e-6,
                'Base vector override did not become visible')
        verify_stage('base vector and metadata override enters warm filter',replacement)
        transition('delete',31,None,lambda:handle.delete(31))
        verify_stage('base deletion cannot leak through cached postings',replacement)
        live_id = handle.count
        inserted = {'bench_group2':'g0','published_at':EPOCH + 42 * DAY}
        record('intent',operation='insert',id=live_id,metadata=inserted,idempotency_key=marker)
        actual = handle.insert(-vectors[103],inserted,idempotency_key=marker)
        require(actual == live_id == count + 163, 'Fresh live allocation differs')
        current[live_id] = inserted
        expected_cardinality += 1
        record('ack',operation='insert',id=live_id,metadata=inserted,expected_cardinality=expected_cardinality,
               journal_bytes=handle.stats()['journal_bytes'])
        verify_stage('live insert enters unchanged warm filter',-vectors[103])
        outside = dict(inserted,published_at=EPOCH + 365 * DAY)
        transition('update',live_id,outside,lambda:handle.update(live_id,vectors[103],outside))
        verify_stage('updated live row at strict upper endpoint is absent',vectors[103])
        transition('update',live_id,inserted,lambda:handle.update(live_id,-vectors[103],inserted))
        verify_stage('updated live row reenters unchanged filter',-vectors[103])
        transition('delete',live_id,None,lambda:handle.delete(live_id))
        verify_stage('live deletion cannot leak through cache',replacement)
        require(handle.insert(-vectors[103],inserted,idempotency_key=marker) == live_id,
                'Deleted insertion receipt disappeared')
        record('idempotent_retry_no_resurrection',id=live_id)
        before = handle.stats()
        require(before['allocated_count'] == initial['allocated_count'] + 1 and
                before['deleted_count'] == initial['deleted_count'] + 2 and
                before['idempotency_records'] == initial['idempotency_records'] + 1,
                'Final allocation/deletion/receipt counts differ')
        query.close(); query = None
        handle.pack_live()
        record('pack_live_checkpoint',stats=handle.stats())
        handle.close(); handle = None
        handle = opened()
        after = handle.stats()
        for key in ('allocated_count','deleted_count','idempotency_records'):
            require(after[key] == before[key], 'Ordinary reopen changed ' + key)
        query = context(args.cache_bytes)
        verify_stage('ordinary reopen preserves cached-filter CRUD semantics',replacement)
        verify_stage('ordinary reopen repeated warm filter',replacement)
        require(np.max(np.abs(normalized(handle.get_vector(37)) - normalized(replacement))) < 2e-6,
                'Base vector override did not survive reopen')
        for doc_id in (31,live_id):
            try:
                handle.get_vector(doc_id)
            except ValueError:
                record('deleted_vector_access_rejected_after_reopen',id=doc_id)
            else:
                raise ValueError('Deleted vector accessible after reopen')
        require(handle.insert(-vectors[103],inserted,idempotency_key=marker) == live_id,
                'Insertion receipt not durable')
        record('reopen_validated',stats=after)
        query.close(); query = None
        handle.close(); handle = None
        for path, before_identity in immutable.items():
            require(identity(Path(path)) == before_identity, 'Immutable source identity changed: ' + path)
        for path, before_sha in small_sha.items():
            require(sha(path) == before_sha, 'Immutable small file or prior proof changed: ' + path)
        final_memory = resources(args.memory_max)
        result = dict(status='pass',scope='Exact functional cache/CRUD and ordinary reopen; no latency or ANN recall claim',
            count=count,dimensions=dimensions,where=WHERE,initial_exact_cardinality=initial_cardinality,
            final_exact_cardinality=expected_cardinality,new_id=live_id,modified_base_ids=[31,37],
            deleted_new_ids=[31,live_id],checks=checks,operation_records=sequence,
            initial_stats=initial,before_reopen=before,after_reopen=after,
            final_private_files=private_files(live),immutable_sources_unchanged=True,
            new_hardlinks=0,large_payload_copies=0,memory=final_memory,
            contract_sha256=sha(output/'contract.json'),finished_ns=time.time_ns())
        atomic(output/'report.json',result)
        print(json.dumps({k:result[k] for k in ('status','new_id','initial_exact_cardinality','final_exact_cardinality')},allow_nan=False))
    except BaseException as exc:
        atomic(output/'failure.json',dict(status='failed',error=repr(exc),operation_records=sequence,
            checks=checks,memory=memory(),time_ns=time.time_ns(),retry='Do not rerun blindly; inspect durable intent/ack journal'))
        raise
    finally:
        if query is not None:
            query.close()
        if handle is not None:
            handle.close()
        atomic(output/'terminal-memory.json',memory())


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('base','index','residual','live','library','prior-report','output','ordered-rank'):
        parser.add_argument('--'+name,type=Path,required=True)
    parser.add_argument('--cache-bytes',type=int,default=268_435_456)
    parser.add_argument('--memory-max',type=int,default=4_000_000_000)
    parser.add_argument('--nprobe',type=int,default=2048)
    parser.add_argument('--rerank',type=int,default=400)
    parser.add_argument('--reserve-bytes',type=int,default=48_000_000_000)
    run(parser.parse_args())
