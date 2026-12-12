"""Synthetic functional stress: native fission + exact date/category under live writes.

Run in a fresh cgroup to bound TOTAL memory, including caches and checkpoints.
This is not a 113M corpus/recall qualification or a billion-vector projection.
The output directory must be new; index and raw evidence are retained on failure.
"""
import argparse
import datetime
import hashlib
import json
import math
import os
import platform
from pathlib import Path
import resource
import threading
import time

import numpy as np
from fissiondb import AnchorIndex
from fissiondb._anchor_native import _lib

START = 1_798_761_600_000_000


def write(path, value):
    temporary = path.with_suffix('.tmp')
    with temporary.open('w') as stream:
        json.dump(value, stream, indent=2, allow_nan=False)
        stream.write('\n'); stream.flush(); os.fsync(stream.fileno())
    temporary.replace(path)


def memory():
    group = next(row.split(':', 2)[2] for row in Path('/proc/self/cgroup').read_text().splitlines()
                 if row.startswith('0:'))
    root = Path('/sys/fs/cgroup') / group.lstrip('/')
    result = {'rss_peak_bytes': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024}
    for name in ('memory.max', 'memory.peak', 'memory.current', 'memory.swap.max', 'memory.swap.current'):
        value = (root / name).read_text().strip()
        result[name] = int(value) if value != 'max' else value
    result['memory.events'] = dict((k, int(v)) for k, v in
                                   (row.split() for row in (root/'memory.events').read_text().splitlines()))
    return result


def distribution(values):
    ordered = sorted(values)
    return {'count': len(values), 'p50_ms': float(np.median(ordered)),
            'p95_ms': ordered[math.ceil(.95*len(ordered))-1], 'max_ms': ordered[-1]}


def run(output, count, dim):
    output.mkdir(parents=True, exist_ok=False)
    root = Path(__file__).resolve().parents[1]
    inputs = [root/name for name in ('scripts/fissiondb/anchors.py',
        'scripts/fissiondb/_anchor_ordered.py', 'scripts/fissiondb/_anchor_schema.py',
        'scripts/fissiondb/_ordered_meta.py', 'scripts/fissiondb/metatypes.py',
        'src/anchor.c', 'src/anchor_live.c', 'src/anchor.h', 'src/anchor_live.h')]
    inputs.extend([Path(__file__).resolve(), Path(_lib._name).resolve()])
    provenance = {'started_utc':datetime.datetime.now(datetime.timezone.utc).isoformat(),
        'machine':platform.machine(), 'kernel':platform.release(),
        'files':[{'path':str(path), 'sha256':hashlib.sha256(path.read_bytes()).hexdigest()}
                 for path in inputs]}
    write(output/'provenance.json', provenance)
    index_path = output / 'index'
    stop = threading.Event()
    accepted = [0]
    failures, latencies, checkpoints, receipts = [], [], [], []
    q = np.random.default_rng(411).normal(size=dim).astype(np.float32)
    stats_before = memory()
    assert stats_before['memory.max'] != 'max' and stats_before['memory.max'] <= 2_000_000_000
    assert stats_before['memory.swap.max'] == 0
    started = time.monotonic()
    with AnchorIndex.create(index_path, dim, cell_capacity=512, max_cells=4096,
                            ordered_fields={'date': 'timestamp'}, auto_pack_bytes=0) as index:
        def reader():
            try:
                with index.context(nprobe=4096, rerank=400, memory_bytes=1_000_000_000) as query:
                    with (output/'queries.jsonl').open('x') as raw:
                        while not stop.is_set():
                            n = accepted[0]
                            if n < 512:
                                stop.wait(.005)
                                continue
                            lower = n//4
                            before = time.perf_counter()
                            ids, scores, details = query.search(q, where={
                                'category': 'kept', 'date': {'gte': START+lower, 'lt': START+n}})
                            elapsed = (time.perf_counter()-before)*1000
                            assert len(ids) == 10 and len(set(map(int, ids))) == 10
                            assert all(int(i)%4 == 0 and lower <= int(i) < n for i in ids)
                            assert np.isfinite(scores).all()
                            raw.write(json.dumps({'accepted_before': n, 'total_ms': elapsed,
                                'ids': list(map(int, ids)), 'scores': list(map(float, scores)),
                                'native_ms': details['total_ms']})+'\n')
                            raw.flush()
                            latencies.append(elapsed)
            except BaseException as exc:
                failures.append(repr(exc)); stop.set()

        reader_thread = threading.Thread(target=reader)
        reader_thread.start()
        try:
            rng = np.random.default_rng(412)
            for lo in range(0, count, 256):
                if failures:
                    raise RuntimeError(failures)
                hi = min(count, lo+256)
                vectors = rng.normal(size=(hi-lo, dim)).astype(np.float32)
                metadata = [{'category': 'kept' if i%4 == 0 else 'other', 'date': START+i}
                            for i in range(lo, hi)]
                keys = [f'row-{i}' for i in range(lo, hi)]
                before = time.perf_counter()
                ids = index.insert_batch(vectors, metadata, idempotency_keys=keys, group_commit=True)
                receipts.append((time.perf_counter()-before)*1000)
                assert list(map(int, ids)) == list(range(lo, hi))
                accepted[0] = hi
                if hi in (32768, 65536, 98304):
                    before = time.perf_counter()
                    index.pack_live()
                    checkpoints.append({'accepted': hi, 'milliseconds': (time.perf_counter()-before)*1000})
                if hi%4096 == 0:
                    write(output/'progress.json', {'status': 'running', 'accepted': hi,
                        'queries': len(latencies), 'seconds': time.monotonic()-started, 'memory': memory()})
            before = time.perf_counter()
            index.flush_fission()
            drain_seconds = time.perf_counter()-before
        finally:
            stop.set(); reader_thread.join(timeout=120)
            assert not reader_thread.is_alive()
        assert not failures and latencies
        # Atomic replacement crosses both filters; deletion removes a former match.
        index.update(0, q, {'category': 'latest', 'date': START-1})
        index.delete(4)
        with index.context(nprobe=4096, rerank=400) as query:
            ids, scores, _ = query.search(q, where={'category': 'latest', 'date': {'lt': START}})
            assert list(ids) == [0] and abs(float(scores[0])-1) < 2e-6
            assert not len(query.search(q, where={'category':'kept', 'date':{'eq':START+4}})[0])
        before_close = index.stats()
        assert before_close['fission']['splits'] > 0
        topology = index.fission_stats
    with AnchorIndex(index_path, index_path/'base.f16bin', residual_dir=index_path/'residual',
                     live_dir=index_path/'live', auto_pack_bytes=0) as reopened:
        assert reopened.count == count and reopened.deleted_count == 1
        assert reopened.ordered_fields == {'date':'timestamp'}
        with reopened.context(nprobe=4096, rerank=400) as query:
            assert list(query.search(q, where={'category':'latest', 'date':{'lt':START}})[0]) == [0]
        reopened_stats = reopened.stats()
    digest = hashlib.sha256()
    with (output/'queries.jsonl').open('rb') as raw:
        while chunk := raw.read(1024*1024):
            digest.update(chunk)
    final_memory = memory()
    assert all(final_memory['memory.events'][k] == 0 for k in ('oom', 'oom_kill', 'oom_group_kill'))
    assert final_memory['memory.swap.current'] == 0
    report = {'status':'complete', 'scope':'synthetic native fission functional stress, not 113M qualification',
        'provenance':provenance,
        'documents_inserted':count, 'dimensions':dim, 'bm25':False, 'seconds':time.monotonic()-started,
        'search_during_ingestion_and_drain':distribution(latencies),
        'batch_ack_256_vectors':distribution(receipts),
        'checkpoints':checkpoints, 'drain_seconds':drain_seconds, 'fission':topology,
        'reopened':reopened_stats, 'memory':final_memory,
        'query_rows_sha256':digest.hexdigest(),
        'configuration':{'cell_capacity':512, 'max_cells':4096, 'nprobe':4096, 'rerank':400,
                         'query_seed':411, 'ingestion_seed':412, 'cpus':sorted(os.sched_getaffinity(0))},
        'recall_measured':False, 'searches_checked_for_filter_membership_and_unique_ids':True}
    write(output/'report.json', report)
    print(json.dumps(report), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--count', type=int, default=110592)
    parser.add_argument('--dim', type=int, default=1024)
    args = parser.parse_args()
    if args.count <= 100000 or args.count%256 or not 1 <= args.dim <= 1024:
        parser.error('Use a multiple of 256 above 100000 and a supported dimension')
    try:
        run(args.output, args.count, args.dim)
    except BaseException as exc:
        if args.output.is_dir():
            write(args.output/'failure.json', {'error':repr(exc), 'memory':memory()})
        raise
