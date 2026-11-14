#!/usr/bin/env python3
"""Immutable 128/256/384/512 -> 512 bit residual cascade; build and query run separately."""
import os
os.environ.update(OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1')

import argparse
import ctypes as C
import fcntl
import hashlib
import json
import math
from pathlib import Path
import platform
import resource
import subprocess
import time

import numpy as np


ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
SOURCE = Path('/root/fission-qdrant10m-aws-20261003/benchmark/collection')
QUERIES = Path('/root/fission-qdrant10m-aws-20261003/queries')


class Stats(C.Structure):
    _fields_ = [(k, C.c_double) for k in
                ('total_ms', 'route_ms', 'read_ms', 'score_ms', 'rerank_ms')] + [
        (k, C.c_uint64) for k in
        ('stage1_reads', 'stage1_bytes', 'stage1_scored', 'stage2_reads',
         'stage2_bytes', 'stage2_scored', 'rerank_reads', 'rerank_bytes',
         'owned_bytes')]


class ReferenceStats(C.Structure):
    _fields_ = [(k, C.c_double) for k in
                ('total_ms', 'route_ms', 'read_ms', 'score_ms', 'rerank_ms')] + [
        (k, C.c_uint64) for k in
        ('pages', 'bytes', 'scored', 'rerank_reads', 'rerank_bytes', 'rounds',
         'neighbors', 'owned_bytes')]


def compile(out, bits=128):
    if bits not in (128, 256, 384, 512):
        raise ValueError('Cascade prefix must have 128, 256, 384 or 512 bits')
    flags = (['-march=armv8.2-a+dotprod+fp16'] if platform.machine() == 'aarch64'
             else ['-march=x86-64'])
    subprocess.run([
        'cc', '-O3', *flags, f'-DRC_BITS={bits}', '-Wall', '-Wextra', '-Wno-unused-parameter',
        '-Wno-misleading-indentation', '-std=c11', '-fopenmp', '-shared', '-fPIC',
        str(HERE / 'residual_cascade.c'),
        str(HERE.parent / 'page_graph/readonly_live.c'), '-o', str(out), '-lm',
        '-fopenmp', '-luring', '-lroaring', '-lxxhash', '-lpthread', '-lcurl',
    ], check=True)


def library(path, bits=None):
    result = C.CDLL(str(path.resolve()))
    result.rc_bits.argtypes = []
    result.rc_bits.restype = C.c_uint32
    if bits is not None and result.rc_bits() != bits:
        raise ValueError(f'Library has {result.rc_bits()} prefix bits; requested {bits}')
    result.rc_build.argtypes = [C.c_char_p] * 3 + [C.c_uint32, C.c_uint64]
    result.rc_build.restype = C.c_int
    result.rc_open.argtypes = [C.c_char_p, C.c_char_p]
    result.rc_open.restype = C.c_void_p
    result.rc_set_prefix_scale.argtypes = [C.c_void_p, C.c_float]
    result.rc_set_prefix_scale.restype = C.c_int
    if hasattr(result,'rc_configure_io'):
        result.rc_configure_io.argtypes=[C.c_void_p]+[C.c_uint32]*4
        result.rc_configure_io.restype=C.c_int
    result.rc_close.argtypes = [C.c_void_p]
    result.rc_close.restype = None
    result.rc_query.argtypes = [C.c_void_p, C.c_void_p] + [C.c_uint32] * 3 + [
        C.c_void_p, C.c_void_p, C.POINTER(Stats)]
    result.rc_query.restype = C.c_int
    if hasattr(result,'rc_query_bonus'):
        result.rc_query_bonus.argtypes=[C.c_void_p,C.c_void_p]+[C.c_uint32]*4+[C.c_void_p,C.c_void_p,C.POINTER(Stats)]
        result.rc_query_bonus.restype=C.c_int
    result.pg_reference_open.argtypes = [C.c_char_p, C.c_uint32, C.c_uint64]
    result.pg_reference_open.restype = C.c_void_p
    result.pg_reference_close.argtypes = [C.c_void_p]
    result.pg_reference_close.restype = None
    result.pg_reference_query.argtypes = [C.c_void_p, C.c_void_p] + [
        C.c_uint32, C.c_uint32, C.c_void_p, C.c_void_p,
        C.POINTER(ReferenceStats)]
    result.pg_reference_query.restype = C.c_int
    return result


def resources():
    result = {'maxrss_bytes': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024}
    status = Path('/proc/self/status').read_text()
    result['rss_bytes'] = int(status.split('VmRSS:')[1].split()[0]) * 1024
    group = next((line.split('::', 1)[1] for line in
                  Path('/proc/self/cgroup').read_text().splitlines()
                  if line.startswith('0::')), None)
    if group is not None:
        cgroup = Path('/sys/fs/cgroup') / group.lstrip('/')
        for name in ('memory.current', 'memory.peak', 'memory.max',
                     'memory.swap.max', 'memory.events', 'memory.stat'):
            if (cgroup / name).exists():
                result[name] = (cgroup / name).read_text().strip()
    return result


def save(path, value):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, indent=2) + '\n')
    temporary.replace(path)


def snapshot(source):
    result = {}
    for relative in ('meta.txt', 'live/fission.state', 'live/fission.codes',
                     'live/live.log'):
        stat = (source / relative).stat()
        result[relative] = {'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns,
                            'inode': stat.st_ino}
    return result


def physical_bytes():
    rows = dict(line.split(':', 1) for line in Path('/proc/self/io').read_text().splitlines())
    return int(rows['read_bytes'])


def configuration(args):
    return {k: str(v) if isinstance(v, Path) else v for k, v in vars(args).items()}


def references(path):
    if path is None:
        return {}
    rows = [json.loads(line) for line in path.read_text().splitlines() if line]
    result = {}
    for row in rows:
        if row.get('mode', 'reference') != 'reference':
            raise ValueError('Comparison input must contain reference rows only')
        key = (row['query'], row.get('probes', row.get('budget')), row['rerank'])
        if key in result:
            raise ValueError(f'Duplicate reference row: {key}')
        result[key] = row
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=['build', 'query', 'repack'])
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--parent',type=Path)
    parser.add_argument('--tile',type=int,default=64)
    parser.add_argument('--source', type=Path, default=SOURCE)
    parser.add_argument('--queries', type=Path, default=QUERIES / 'queries.npy')
    parser.add_argument('--truth', type=Path, default=QUERIES / 'gt-10000000.npz')
    parser.add_argument('--library', type=Path)
    parser.add_argument('--bits', type=int, choices=[128, 256, 384, 512], default=128)
    parser.add_argument('--prefix-scale', type=float,
                        help='Override first-stage residual multiplier; default 512 / bits')
    parser.add_argument('--suffix-io',choices=['baseline','coalesce','pipeline'],default='baseline')
    parser.add_argument('--max-run-pages',type=int,default=32)
    parser.add_argument('--gap-pages',type=int,default=0)
    parser.add_argument('--early-reject',action='store_true')
    parser.add_argument('--cpu', type=int, default=17)
    parser.add_argument('--count', type=int, default=64)
    parser.add_argument('--start', type=int, default=0)
    parser.add_argument('--probes', type=int, nargs='+', default=[1536, 1024])
    parser.add_argument('--pools', type=int, nargs='+', default=[2000, 4000, 8000, 16000])
    parser.add_argument('--bonus-pool',type=int,default=0)
    parser.add_argument('--rerank', type=int, default=400)
    parser.add_argument('--mode', choices=['cascade', 'reference'], default='cascade')
    parser.add_argument('--name', default='pilot')
    parser.add_argument('--reference-results', type=Path,
                        help='Reference JSONL with matching query IDs, probes and rerank')
    args = parser.parse_args()
    if (args.count < 1 or args.start < 0 or args.rerank < 10 or
            any(n < 1 for n in args.probes) or
            any(n < 2 * args.rerank for n in args.pools)):
        parser.error('Use positive probes/count, start >= 0, rerank >= 10, and pools >= 2 * rerank')
    if Path(args.name).name != args.name or args.name in ('', '.', '..'):
        parser.error('--name must be a plain filename stem')
    if args.prefix_scale is not None and (
            not math.isfinite(args.prefix_scale) or args.prefix_scale < 0):
        parser.error('--prefix-scale must be finite and nonnegative')

    if not 1<=args.max_run_pages<=2048 or not 0<=args.gap_pages<args.max_run_pages:
        parser.error('Require 1 <= max-run-pages <= 2048 and 0 <= gap-pages < max-run-pages')
    if args.bonus_pool and (args.bonus_pool<max(args.pools) or args.bonus_pool+max(args.pools)>1000000):
        parser.error('Bonus pool must cover the primary pool, with combined capacity <= 1M')
    source = args.source.resolve()
    out = args.output.resolve()
    if out == source or source in out.parents:
        parser.error('Output must be separate from the source collection')
    # Refuse changes through ingestion while taking a consistent read-only snapshot.
    # Opening the existing lock in rb never creates or modifies a source file.
    with (source / 'live/live.lock').open('rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        original = snapshot(source)
        state = source / 'live/fission.state'
        checkpoint = hashlib.sha256(state.read_bytes()).hexdigest()
        meta = (source / 'meta.txt').read_text().split()
        input_dim, seed = int(meta[8]), int(meta[6])
        libpath = args.library.resolve() if args.library else out / 'residual_cascade.so'

        if args.phase == 'repack':
            if args.parent is None or not 1<=args.tile<=65536:
                parser.error('Repack requires --parent and tile in 1..65536')
            parent=args.parent.resolve()
            before_parent={name:{'size':(parent/name).stat().st_size,'mtime_ns':(parent/name).stat().st_mtime_ns,'inode':(parent/name).stat().st_ino} for name in ('meta.bin','prefix.bin','suffix.bin')}
            provenance=json.loads((parent/'provenance.json').read_text())
            if provenance['checkpoint_sha256']!=checkpoint or provenance['source_files']!=original or provenance.get('bits',128)!=args.bits:
                raise RuntimeError('Repack source does not match the collection and bits')
            out.mkdir(parents=True,exist_ok=False)
            if not args.library:compile(libpath,args.bits)
            lib=library(libpath,args.bits)
            lib.rc_repack.argtypes=[C.c_char_p,C.c_char_p,C.c_uint32];lib.rc_repack.restype=C.c_int
            started=time.monotonic();result=lib.rc_repack(os.fsencode(parent),os.fsencode(out),args.tile)
            if result:raise RuntimeError(f'Repack failed: {result}; partial output preserved')
            assert snapshot(source)==original and hashlib.sha256(state.read_bytes()).hexdigest()==checkpoint
            after_parent={name:{'size':(parent/name).stat().st_size,'mtime_ns':(parent/name).stat().st_mtime_ns,'inode':(parent/name).stat().st_ino} for name in before_parent}
            assert before_parent==after_parent
            provenance.update(parent=str(parent),parent_meta_sha256=hashlib.sha256((parent/'meta.bin').read_bytes()).hexdigest(),repack_tile=args.tile,configuration=configuration(args),library_sha256=hashlib.sha256(libpath.read_bytes()).hexdigest())
            save(out/'provenance.json',provenance)
            save(out/'build.json',{'seconds':time.monotonic()-started,'resources':resources(),'file_bytes':{name:(out/name).stat().st_size for name in ('prefix.bin','suffix.bin','meta.bin')},'provenance':provenance})
            save(out/'progress-build.json',{'phase':'built'})
            return
        if args.phase == 'build':
            out.mkdir(parents=True, exist_ok=False)
            if not args.library:
                compile(libpath, args.bits)
            provenance = {
                'source': str(source), 'checkpoint_sha256': checkpoint,
                'source_files': original, 'input_dim': input_dim, 'seed': seed,
                'bits': args.bits,
                'library_sha256': hashlib.sha256(libpath.read_bytes()).hexdigest(),
                'code_sha256': hashlib.sha256((HERE / 'residual_cascade.c').read_bytes()).hexdigest(),
                'configuration': configuration(args),
            }
            save(out / 'provenance.json', provenance)
            save(out / 'progress-build.json', {'phase': 'building'})
            started = time.monotonic()
            result = library(libpath, args.bits).rc_build(
                os.fsencode(state), os.fsencode(source / 'live/fission.codes'),
                os.fsencode(out), input_dim, seed)
            if result != 0:
                save(out / 'progress-build.json', {'phase': 'failed', 'return_code': result})
                raise RuntimeError(f'rc_build failed: {result}; keep partial output for diagnosis')
            if snapshot(source) != original or hashlib.sha256(state.read_bytes()).hexdigest() != checkpoint:
                raise RuntimeError('Source collection changed during build')
            save(out / 'build.json', {
                'seconds': time.monotonic() - started, 'resources': resources(),
                'file_bytes': {name: (out / name).stat().st_size for name in
                               ('prefix.bin', 'suffix.bin', 'meta.bin')},
                'provenance': provenance,
            })
            save(out / 'progress-build.json', {'phase': 'built'})
            return

        if not out.is_dir():
            parser.error('Query output directory must already exist; build first')
        provenance = json.loads((out / 'provenance.json').read_text())
        if (provenance['checkpoint_sha256'] != checkpoint or
                provenance['source_files'] != original or
                provenance['input_dim'] != input_dim or provenance['seed'] != seed or
                provenance.get('bits', 128) != args.bits):
            raise RuntimeError('Source collection no longer matches the cascade build')
        result_path, raw_path = out / (args.name + '.json'), out / (args.name + '.jsonl')
        progress_path = out / ('progress-' + args.name + '.json')
        if any(path.exists() for path in (result_path, raw_path, progress_path)):
            parser.error('Result name already exists; choose another --name')
        if args.cpu not in os.sched_getaffinity(0):
            parser.error(f'CPU {args.cpu} is not in the allowed affinity mask')
        os.sched_setaffinity(0, {args.cpu})
        comparison = references(args.reference_results)
        queries = np.load(args.queries, mmap_mode='r')
        if args.start + args.count > len(queries):
            parser.error('Requested query range exceeds the query file')
        queries = np.ascontiguousarray(queries[args.start:args.start + args.count], dtype=np.float32)
        if queries.ndim != 2 or queries.shape[1] != input_dim:
            parser.error(f'Expected query shape [n, {input_dim}]')
        truth_file = np.load(args.truth)
        truth = truth_file['ids'] if isinstance(truth_file, np.lib.npyio.NpzFile) else truth_file
        truth = np.array(truth[args.start:args.start + args.count, :10], copy=True)
        if isinstance(truth_file, np.lib.npyio.NpzFile):
            truth_file.close()
        if truth.shape != (args.count, 10):
            parser.error('Ground truth must have ten neighbors for every requested query')
        library_handle = library(libpath, args.bits)
        before_open = resources()
        started = time.monotonic()
        if args.mode == 'cascade':
            handle = library_handle.rc_open(os.fsencode(out), os.fsencode(source / 'live/live.log'))
        else:
            handle = library_handle.pg_reference_open(os.fsencode(source), input_dim, seed)
        if not handle:
            raise RuntimeError(f'Failed to open {args.mode} index')
        effective_prefix_scale = None
        if args.mode == 'cascade':
            effective_prefix_scale = C.c_float(
                512 / args.bits if args.prefix_scale is None else args.prefix_scale).value
            if library_handle.rc_set_prefix_scale(handle, effective_prefix_scale) != 0:
                library_handle.rc_close(handle)
                raise RuntimeError(f'Invalid prefix scale: {effective_prefix_scale}')
        if args.mode=='cascade':
            io_mode={'baseline':0,'coalesce':1,'pipeline':2}[args.suffix_io]
            if hasattr(library_handle,'rc_configure_io'):
                assert library_handle.rc_configure_io(handle,io_mode,args.max_run_pages,args.gap_pages,int(args.early_reject))==0
            elif io_mode or args.early_reject:
                raise RuntimeError('Selected library does not support IO options')
        opening = time.monotonic() - started
        after_open = resources()
        summaries = []
        try:
            with raw_path.open('x') as raw:
                for probes in args.probes:
                    for pool in (args.pools if args.mode == 'cascade' else [None]):
                        rows = []
                        order = np.random.default_rng(149).permutation(args.count)
                        for qi in order:
                            ids = np.full(10, 2**32 - 1, np.uint32)
                            scores = np.empty(10, np.float32)
                            stats = Stats() if args.mode == 'cascade' else ReferenceStats()
                            io_before = physical_bytes()
                            began = time.perf_counter_ns()
                            if args.mode == 'cascade' and args.bonus_pool:
                                count = library_handle.rc_query_bonus(handle, queries[qi].ctypes.data,probes,pool,args.bonus_pool,args.rerank,ids.ctypes.data,scores.ctypes.data,C.byref(stats))
                            elif args.mode == 'cascade':
                                count = library_handle.rc_query(
                                    handle, queries[qi].ctypes.data, probes, pool, args.rerank,
                                    ids.ctypes.data, scores.ctypes.data, C.byref(stats))
                            else:
                                count = library_handle.pg_reference_query(
                                    handle, queries[qi].ctypes.data, probes, args.rerank,
                                    ids.ctypes.data, scores.ctypes.data, C.byref(stats))
                            elapsed_ms = (time.perf_counter_ns() - began) / 1e6
                            read_bytes = physical_bytes() - io_before
                            if count != 10:
                                raise RuntimeError(f'Query {int(qi) + args.start} returned {count}')
                            row = {
                                'mode': args.mode, 'query': int(qi) + args.start,
                                'probes': probes, 'pool': pool, 'rerank': args.rerank,
                                'bits': args.bits,
                                'bonus_pool':args.bonus_pool, 'suffix_io': args.suffix_io, 'max_run_pages': args.max_run_pages, 'gap_pages': args.gap_pages, 'early_reject':args.early_reject,
                                'prefix_scale': effective_prefix_scale,
                                'ms': elapsed_ms,
                                'recall': len(set(map(int, ids)) & set(map(int, truth[qi]))) / 10,
                                'ids': ids.tolist(), 'scores': scores.tolist(),
                                'stats': {k: getattr(stats, k) for k, _ in stats._fields_},
                                'physical_read_bytes': read_bytes,
                            }
                            if comparison:
                                key = (row['query'], probes, args.rerank)
                                if key not in comparison:
                                    raise RuntimeError(f'No matching reference row: {key}')
                                baseline = comparison[key]
                                same_scanned_assignments = (
                                    row['stats'].get('stage1_scored', row['stats'].get('scored')) ==
                                    baseline['stats']['scored'])
                                row['reference_comparison'] = {
                                    'same_ranked_ids': row['ids'] == baseline['ids'],
                                    'same_id_set': set(row['ids']) == set(baseline['ids']),
                                    'same_ranked_scores': row['scores'] == baseline['scores'],
                                    'same_scanned_assignments': same_scanned_assignments,
                                    'recall_delta': row['recall'] - baseline['recall'],
                                }
                                if not same_scanned_assignments:
                                    raw.write(json.dumps(row) + '\n')
                                    raw.flush()
                                    raise RuntimeError(f'Scanned assignment count differs from reference: {key}')
                            rows.append(row)
                            raw.write(json.dumps(row) + '\n')
                            if len(rows) % 16 == 0:
                                raw.flush()
                                save(progress_path, {'phase': 'query', 'mode': args.mode,
                                     'probes': probes, 'pool': pool, 'done': len(rows),
                                     'count': args.count})
                        summary = {
                            'probes': probes, 'pool': pool, 'bits': args.bits,
                            'prefix_scale': effective_prefix_scale,
                            'recall': float(np.mean([r['recall'] for r in rows])),
                            'p50_ms': float(np.median([r['ms'] for r in rows])),
                            'p95_ms': float(np.percentile([r['ms'] for r in rows], 95)),
                            'mean_physical_read_bytes': float(np.mean([r['physical_read_bytes'] for r in rows])),
                            'mean_stats': {k: float(np.mean([r['stats'][k] for r in rows]))
                                           for k, _ in stats._fields_},
                            'resources': resources(),
                        }
                        if comparison:
                            summary['reference_comparison'] = {
                                name: float(np.mean([r['reference_comparison'][name] for r in rows]))
                                for name in rows[0]['reference_comparison']}
                        summaries.append(summary)
                        raw.flush()
                        print(json.dumps({k: v for k, v in summary.items() if k != 'resources'}), flush=True)
        except Exception as error:
            save(progress_path, {'phase': 'failed', 'error': str(error), 'resources': resources()})
            raise
        finally:
            if args.mode == 'cascade':
                library_handle.rc_close(handle)
            else:
                library_handle.pg_reference_close(handle)
        if snapshot(source) != original or hashlib.sha256(state.read_bytes()).hexdigest() != checkpoint:
            raise RuntimeError('Source collection changed during query')
        save(result_path, {
            'opening_seconds': opening, 'before_open': before_open, 'after_open': after_open,
            'after_close': resources(), 'results': summaries, 'configuration': configuration(args),
            'library_sha256': hashlib.sha256(libpath.read_bytes()).hexdigest(),
            'checkpoint_sha256': checkpoint, 'source_files': original,
        })
        save(progress_path, {'phase': 'query_complete', 'mode': args.mode, 'name': args.name})


if __name__ == '__main__':
    main()
