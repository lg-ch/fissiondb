#!/usr/bin/env python3
"""Immutable static-index cascade experiment; preserve source and shared f16 base."""
import os
os.environ.update(OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1')
import argparse
import ctypes as C
import fcntl
import hashlib
import json
from pathlib import Path
import platform
import random
import subprocess
import time

import numpy as np
from run import Stats, configuration, physical_bytes, resources, save

HERE = Path(__file__).resolve().parent
SOURCE = Path('/root/mangrove-datasets/msmarco-e78737fe')
WORKLOAD = Path('/root/mangrove-robust-calibration/workload.npz')


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for b in iter(lambda: f.read(4 * 1024 * 1024), b''):
            h.update(b)
    return h.hexdigest()


def snapshot(index, residual, base):
    paths = [index / n for n in ('meta.txt', 'anchors.bin', 'offs.bin', 'scale.bin', 'blocks.bin')]
    paths += [residual / n for n in ('residual.meta', 'residual.checkpoint', 'res512.bin')]
    paths.append(base)
    result = {}
    for p in paths:
        st = p.stat()
        result[str(p)] = dict(size=st.st_size, device=st.st_dev, inode=st.st_ino,
                              mtime_ns=st.st_mtime_ns, allocated_bytes=st.st_blocks * 512)
    return result


def compile_library(path, bits):
    flags = (['-march=armv8.2-a+dotprod+fp16'] if platform.machine() == 'aarch64'
             else ['-march=x86-64'])
    subprocess.run(['cc', '-O3', *flags, f'-DRC_BITS={bits}', '-Wall', '-Wextra',
                    '-Wno-unused-parameter', '-Wno-misleading-indentation', '-std=c11',
                    '-fopenmp', '-shared', '-fPIC', str(HERE / 'static_cascade.c'),
                    str(HERE.parent / 'page_graph/readonly_live.c'), '-o', str(path),
                    '-lm', '-fopenmp', '-luring', '-lroaring', '-lxxhash', '-lpthread',
                    '-lcurl'], check=True)


def library(path, bits):
    lib = C.CDLL(str(path.resolve()))
    lib.sc_bits.argtypes = []
    lib.sc_bits.restype = C.c_uint32
    assert lib.sc_bits() == bits
    lib.sc_build.argtypes = [C.c_char_p] * 4
    lib.sc_build.restype = C.c_int
    lib.sc_open.argtypes = [C.c_char_p] * 2
    lib.sc_open.restype = C.c_void_p
    lib.sc_reference_open.argtypes = [C.c_char_p] * 3
    lib.sc_reference_open.restype = C.c_void_p
    lib.sc_reference_prepare.argtypes = [C.c_void_p, C.c_uint32, C.c_uint32]
    lib.sc_reference_prepare.restype = C.c_int
    lib.sc_query.argtypes = [C.c_void_p, C.c_void_p] + [C.c_uint32] * 3 + [
        C.c_void_p, C.c_void_p, C.POINTER(Stats)]
    lib.sc_query.restype = C.c_int
    lib.sc_reference_query.argtypes = [C.c_void_p, C.c_void_p] + [C.c_uint32] * 2 + [
        C.c_void_p, C.c_void_p, C.POINTER(Stats)]
    lib.sc_reference_query.restype = C.c_int
    for name in ('sc_close', 'sc_reference_close'):
        getattr(lib, name).argtypes = [C.c_void_p]
        getattr(lib, name).restype = None
    lib.rc_configure_io.argtypes = [C.c_void_p] + [C.c_uint32] * 4
    lib.rc_configure_io.restype = C.c_int
    return lib


def native_copy(args, before):
    args.output.mkdir(parents=True, exist_ok=False)
    source = args.residual / 'res512.bin'
    target = args.output / 'res512.bin'
    h = hashlib.sha256()
    copied = 0
    start = time.perf_counter()
    with source.open('rb', buffering=0) as src, target.open('xb', buffering=0) as dst:
        while True:
            buf = src.read(4 * 1024 * 1024)
            if not buf:
                break
            h.update(buf)
            view = memoryview(buf)
            while view:
                n = dst.write(view)
                if not n:
                    raise OSError('Short native-copy write')
                view = view[n:]
            copied += len(buf)
            if copied % (256 * 1024 * 1024) == 0:
                os.fdatasync(dst.fileno())
                for fd in (src.fileno(), dst.fileno()):
                    os.posix_fadvise(fd, 0, copied, os.POSIX_FADV_DONTNEED)
                save(args.output / 'progress-copy.json', dict(bytes=copied, total=source.stat().st_size))
        os.fsync(dst.fileno())
        for fd in (src.fileno(), dst.fileno()):
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    copy_seconds = time.perf_counter() - start
    assert digest(target) == h.hexdigest()
    for name in ('residual.meta', 'residual.checkpoint'):
        with (args.output / name).open('xb') as f:
            f.write((args.residual / name).read_bytes())
            f.flush()
            os.fsync(f.fileno())
    (args.output / 'residual.lock').touch(exist_ok=False)
    assert snapshot(args.index, args.residual, args.base) == before
    save(args.output / 'copy.json', dict(configuration=configuration(args), source=before,
         bytes=copied, sha256=h.hexdigest(), copy_seconds=copy_seconds,
         source_unchanged=True, destination_inode=target.stat().st_ino,
         note='Fresh residual payload only; index anchors and exact f16 base remain shared.'))
    save(args.output / 'progress-copy.json', dict(phase='complete', bytes=copied))
    print(json.dumps(dict(copied_bytes=copied, seconds=copy_seconds)), flush=True)


def build(args, before):
    args.output.mkdir(parents=True, exist_ok=False)
    path = args.library or args.output / 'static_cascade.so'
    if args.library is None:
        compile_library(path, args.bits)
    lib = library(path, args.bits)
    start = time.perf_counter()
    rc = lib.sc_build(os.fsencode(args.index), os.fsencode(args.residual),
                      os.fsencode(args.base), os.fsencode(args.output))
    elapsed = time.perf_counter() - start
    assert snapshot(args.index, args.residual, args.base) == before
    if rc != 0:
        save(args.output / 'failure.json', dict(phase='build', code=rc, seconds=elapsed))
        raise RuntimeError(f'Static cascade conversion failed: {rc}')
    save(args.output / 'provenance.json', dict(configuration=configuration(args), source=before,
         bits=args.bits, library_sha256=digest(path), source_unchanged=True,
         note='Existing residual bytes and cell membership retained; no vector rebuild.'))
    save(args.output / 'build.json', dict(seconds=elapsed, resources=resources(),
         files={p.name: p.stat().st_size for p in args.output.iterdir() if p.is_file()}))
    print(json.dumps(dict(phase='built', seconds=elapsed, bits=args.bits)), flush=True)


def query(args, before):
    args.output.mkdir(parents=True, exist_ok=True)
    output = args.output / (args.name + '.jsonl')
    if output.exists() or output.with_suffix('.json').exists():
        raise FileExistsError(output)
    if args.library is None:
        raise ValueError('Query requires a frozen --library')
    library_hash = digest(args.library)
    workload_hash = digest(args.workload)
    lib = library(args.library, args.bits)
    z = np.load(args.workload, allow_pickle=False)
    ids_q = np.flatnonzero(z['partitions'] == args.split).tolist()
    ids_q = ids_q[args.start:args.start + args.count]
    if len(ids_q) != args.count:
        raise ValueError('Insufficient queries in requested split')
    random.Random(args.order_seed).shuffle(ids_q)
    queries = z['queries']
    truth = z['ids']
    assert queries.shape[1] == 1024 and truth.shape[1] >= 10
    before_open = resources()
    start = time.perf_counter()
    if args.mode == 'native':
        handle = lib.sc_reference_open(os.fsencode(args.index), os.fsencode(args.residual), os.fsencode(args.base))
    else:
        if args.data is None:
            raise ValueError('Cascade requires --data')
        provenance = json.loads((args.data / 'provenance.json').read_text())
        assert provenance['source'] == before and provenance['bits'] == args.bits
        handle = lib.sc_open(os.fsencode(args.data), os.fsencode(args.base))
    if not handle:
        raise RuntimeError(f'Cannot open {args.mode}')
    opening_seconds = time.perf_counter() - start
    after_open = resources()
    exact_fd = os.open(args.base, os.O_RDONLY)
    rows = []
    summaries = []
    progress = args.output / ('progress-' + args.name + '.json')
    try:
        if args.mode == 'cascade':
            assert lib.rc_configure_io(handle, {'baseline': 0, 'coalesce': 1, 'pipeline': 2}[args.suffix_io],
                                       32, 0, int(args.early_reject)) == 0
        with output.open('x') as f:
            for probes in args.probes:
                pools = [None] if args.mode == 'native' else args.pools
                prepare_seconds = 0
                if args.mode == 'native':
                    t = time.perf_counter()
                    assert lib.sc_reference_prepare(handle, probes, args.rerank) == 0
                    prepare_seconds = time.perf_counter() - t
                for pool in pools:
                    phase_rows = []
                    for qi in ids_q:
                        q = np.ascontiguousarray(queries[qi], dtype=np.float32)
                        found = np.empty(10, dtype=np.uint32)
                        scores = np.empty(10, dtype=np.float32)
                        st = Stats()
                        # Same raw-vector cache eviction before both modes; outside search timing.
                        evict_start = time.perf_counter()
                        os.posix_fadvise(exact_fd, 0, 0, os.POSIX_FADV_DONTNEED)
                        evict_ms = (time.perf_counter() - evict_start) * 1000
                        read_before = physical_bytes()
                        start = time.perf_counter()
                        if args.mode == 'native':
                            n = lib.sc_reference_query(handle, q.ctypes.data, probes, args.rerank,
                                found.ctypes.data, scores.ctypes.data, C.byref(st))
                        else:
                            n = lib.sc_query(handle, q.ctypes.data, probes, pool, args.rerank,
                                found.ctypes.data, scores.ctypes.data, C.byref(st))
                        ms = (time.perf_counter() - start) * 1000
                        read_bytes = physical_bytes() - read_before
                        if n != 10 or len(set(found.tolist())) != 10 or not np.isfinite(scores).all():
                            raise RuntimeError(f'Bad search result: query={qi} n={n}')
                        row = dict(query=int(qi), mode=args.mode, bits=args.bits,
                            probes=probes, pool=pool, rerank=args.rerank,
                            ids=found.tolist(), scores=scores.tolist(),
                            recall=len(set(found.tolist()) & set(map(int, truth[qi, :10]))) / 10,
                            ms=ms, eviction_ms_excluded=evict_ms, physical_read_bytes=read_bytes,
                            stats={k: getattr(st, k) for k, _ in st._fields_})
                        f.write(json.dumps(row) + '\n')
                        phase_rows.append(row)
                        if len(phase_rows) % 50 == 0:
                            f.flush()
                            save(progress, dict(phase='query', mode=args.mode, probes=probes,
                                 pool=pool, done=len(phase_rows), total=len(ids_q)))
                    f.flush()
                    rows.extend(phase_rows)
                    summary = dict(probes=probes, pool=pool, queries=len(phase_rows),
                        recall=float(np.mean([r['recall'] for r in phase_rows])),
                        p50_ms=float(np.median([r['ms'] for r in phase_rows])),
                        p95_ms=float(np.percentile([r['ms'] for r in phase_rows], 95)),
                        physical_bytes=float(np.mean([r['physical_read_bytes'] for r in phase_rows])),
                        stages={k: float(np.mean([r['stats'][k] for r in phase_rows])) for k, _ in Stats._fields_},
                        context_prepare_seconds=prepare_seconds, resources=resources())
                    summaries.append(summary)
                    print(json.dumps({k:v for k,v in summary.items() if k not in ('resources','stages')}), flush=True)
    finally:
        os.close(exact_fd)
        (lib.sc_reference_close if args.mode == 'native' else lib.sc_close)(handle)
    assert snapshot(args.index, args.residual, args.base) == before
    assert digest(args.library) == library_hash and digest(args.workload) == workload_hash
    report = dict(configuration=configuration(args), library_sha256=library_hash,
        workload_sha256=workload_hash, source=before, source_unchanged=True,
        affinity=sorted(os.sched_getaffinity(0)),
        thread_environment={k: os.environ[k] for k in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS')},
        opening_seconds=opening_seconds, before_open=before_open, after_open=after_open,
        after_close=resources(), results=summaries,
        notes=['Historical reused query-to-document panel; not previously unseen queries.',
               'Native residual payload copied for fresh-file control; exact f16 base and anchors shared.',
               'Base fadvise and context creation excluded from search latency; O_DIRECT residual IO.',
               'Native owned_bytes=0 means unavailable, not zero RAM. Use RSS and cgroup measurements.'])
    save(output.with_suffix('.json'), report)
    save(progress, dict(phase='complete', searches=len(rows)))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('phase', choices=['copy-native', 'build', 'query'])
    p.add_argument('--index', type=Path, default=SOURCE / 'index-200k')
    p.add_argument('--residual', type=Path, default=SOURCE / 'residual-200k')
    p.add_argument('--base', type=Path, default=SOURCE / 'base.f16bin')
    p.add_argument('--workload', type=Path, default=WORKLOAD)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--data', type=Path)
    p.add_argument('--library', type=Path)
    p.add_argument('--bits', type=int, choices=[128, 256, 384, 512], default=256)
    p.add_argument('--mode', choices=['native', 'cascade'], default='cascade')
    p.add_argument('--name', default='pilot')
    p.add_argument('--cpu', type=int, default=17)
    p.add_argument('--split', choices=['calibration', 'validation'], default='validation')
    p.add_argument('--start', type=int, default=0)
    p.add_argument('--count', type=int, default=600)
    p.add_argument('--order-seed', type=int, default=171126)
    p.add_argument('--probes', nargs='+', type=int, default=[1536])
    p.add_argument('--pools', nargs='+', type=int, default=[4000, 8000])
    p.add_argument('--rerank', type=int, default=400)
    p.add_argument('--suffix-io', choices=['baseline', 'coalesce', 'pipeline'], default='pipeline')
    p.add_argument('--early-reject', action='store_true')
    args = p.parse_args()
    if args.count < 1 or args.start < 0 or args.rerank < 10 or any(v < 1 for v in args.probes) or any(v < 2 * args.rerank for v in args.pools):
        p.error('Invalid query count/probes/pool/rerank')
    if Path(args.name).name != args.name:
        p.error('name must be a plain filename')
    if args.cpu not in os.sched_getaffinity(0):
        p.error(f'CPU {args.cpu} is unavailable')
    os.sched_setaffinity(0, {args.cpu})
    with (args.residual / 'residual.lock').open('rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        before = snapshot(args.index, args.residual, args.base)
        if args.phase == 'copy-native':
            native_copy(args, before)
        elif args.phase == 'build':
            build(args, before)
        else:
            query(args, before)


if __name__ == '__main__':
    main()
