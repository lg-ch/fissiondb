#!/usr/bin/env python3
"""Frozen, filtered DEEP1B96d capacity qualification; no ingestion/multi-client claim.

The 128-query panel excludes all 80 pilot queries. Preparation (metadata and
exact oracle) and single-CPU measurements run in separate cgroups. No measured
result is produced by `freeze`, `prepare`, or the contract tests.
"""
import argparse
import fcntl
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import shutil
import statistics
import struct
import subprocess
import sys
import time

import numpy as np

WORK = Path(__file__).resolve().parent
ROOT = WORK.parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
sys.path.insert(0, str(WORK))
from prepare import atomic, identity, memory, syncdir
from oracle_filtered import oracle as filtered_oracle, metadata, DAY, EPOCH

QUERY_SOURCE = Path('/media/chatelet/mangrove/datasets/deep1b/query.10K.fbin')
TAG_BUILDER = ROOT / 'work/fission-live-113m-20261205/build_base_tags.py'
PINNED_LIBRARY = WORK / 'native-a1/libfissiondb_anchor.so'
PINNED_LIBRARY_SHA = 'd82b54d4015a72c2a502366656b06f7694f35a4dbdfa73cb972aa1e8c6f2eb0e'
COUNT, DIMENSIONS = 1_000_000_000, 96
SEED, LEGACY_SEED = 20261207, 20261206
CALIBRATION_COUNT = VALIDATION_COUNT = 64
PROBES = (128, 256, 512, 1024, 2048, 4096, 8192, 16384)
RERANK, TOP_K, REPEATS = 400, 10, 2
CALIBRATION_TARGET, VALIDATION_TARGET = .99, .98
SEARCH_MEMORY, PREPARATION_MEMORY = 4_000_000_000, 8_000_000_000
CONTEXT_MEMORY, RESERVE = 1_000_000_000, 50_000_000_000
SCOPE = 'Real DEEP1B96d capacity simulation, distinct from semantic113M1024d; no live-ingestion or multi-client capacity claim'


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha_file(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(8 * 1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def json_sha(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def library_path():
    value = os.environ.get('FISSIONDB_ANCHOR_LIBRARY')
    require(bool(value), 'Explicit FISSIONDB_ANCHOR_LIBRARY is required before freezing the protocol')
    path = Path(value).resolve(strict=True)
    require(path == PINNED_LIBRARY.resolve(strict=True) and sha_file(path) == PINNED_LIBRARY_SHA,
            'The1B ANN protocol requires the unchanged native-a1 library used by1M/10M pilots')
    return path


def native_index():
    from fissiondb import AnchorIndex
    from fissiondb._anchor_native import _lib
    require(Path(_lib._name).resolve(strict=True) == library_path(), 'Already loaded native library differs from the frozen override')
    return AnchorIndex


def panel(source=None):
    source = QUERY_SOURCE if source is None else Path(source)
    raw = source.read_bytes()
    require(len(raw) >= 8, 'Truncated DEEP query header')
    n, d = struct.unpack('<II', raw[:8])
    require((n, d) == (10000, 96) and len(raw) == 8 + n * d * 4, 'Unexpected DEEP query source')
    excluded = np.random.default_rng(LEGACY_SEED).choice(n, 80, replace=False)
    eligible = np.setdiff1d(np.arange(n), excluded)
    rng = np.random.default_rng(SEED)
    selected = rng.choice(eligible, CALIBRATION_COUNT + VALIDATION_COUNT, replace=False)
    vectors = np.frombuffer(raw, '<f4', offset=8).reshape(n, d)[selected].copy()
    require(np.isfinite(vectors).all() and np.all(np.linalg.norm(vectors.astype('f8'), axis=1) > 0), 'Invalid query vectors')
    cases = []
    for i, qid in enumerate(selected):
        span = (7, 30, 90, 180)[i % 4]
        start = int(rng.integers(0, 366 - span))
        group, lower, upper = i % 2, EPOCH + start * DAY, EPOCH + (start + span) * DAY
        cases.append(dict(query_id=int(qid), split='calibration' if i < CALIBRATION_COUNT else 'validation',
                          category=group, lower=lower, upper=upper,
                          where={'bench_group2': 'g' + str(group), 'published_at': {'gte': lower, 'lt': upper}}))
    return vectors, cases


def source_files():
    wrapper = ROOT / 'scripts/fissiondb'
    return [Path(__file__), WORK / 'prepare.py', WORK / 'oracle_filtered.py', WORK / 'evaluate.py',
            WORK / 'protocol.json', WORK / 'native-a1/scope.json', WORK / 'cache_reader_guard.py', TAG_BUILDER] + [
        wrapper / name for name in ('__init__.py', 'anchors.py', '_anchor_native.py', '_anchor_schema.py', '_anchor_ordered.py',
                                    '_ordered_meta.py', 'metatypes.py')]


def protocol_value():
    vectors, cases = panel()
    library = library_path()
    excluded = np.random.default_rng(LEGACY_SEED).choice(10000, 80, replace=False).tolist()
    return dict(version='deep1b-filtered-capacity-v1', scope=SCOPE, count=COUNT, dimensions=DIMENSIONS,
                amendment=dict(original_protocol=str(WORK / 'protocol.json'),
                               original_protocol_sha256=sha_file(WORK / 'protocol.json'),
                               previous_panel='seed20261206,16 calibration/64 validation, used by1M/10M pilots',
                               reason='The10M pilot reached its16-query calibration goal but missed98% on untouched validation. Increase independent1B calibration to64 and99% before any1B oracle/validation.',
                               memory_evidence='The1M/10M pilots did not evict served files before opening; their cgroup peaks do not prove ownership of every inherited cached page. This1B protocol requires zero mincore residency before opening.',
                               old_measurements_unchanged=True, all80_pilot_queries_excluded=True),
                query_source_identity=identity(QUERY_SOURCE), query_source_sha256=sha_file(QUERY_SOURCE),
                panel=dict(seed=SEED, selection='default_rng(seed).choice(sorted IDs excluding legacy panel), replace=False',
                           legacy_seed=LEGACY_SEED, excluded_query_ids=excluded, calibration_queries=64, validation_queries=64,
                           query_ids=[case['query_id'] for case in cases], cases_sha256=json_sha(cases),
                           vectors_sha256=hashlib.sha256(vectors.tobytes()).hexdigest(),
                           predicates='Same synthetic category/date family as pilots: alternating g0/g1, 7/30/90/180 days, missing dates for ID%11==0'),
                search=dict(probes=list(PROBES), rerank=RERANK, top_k=TOP_K, calibration_target=CALIBRATION_TARGET,
                            validation_target=VALIDATION_TARGET, passes=REPEATS, cache_regime='retained_after_calibration',
                            pre_open_eviction='fsync+DONTNEED of served files, mincore residency must be zero; accessible readers and named Fission/engine jobs checked, inaccessible processes disclosed',
                            concurrency_limit='Point-in-time checks and coordinator isolation, not globally exhaustive or continuous process exclusion',
                            no_eviction_between_queries=True, cpu_affinity=[5], threads=1, total_memory_bytes=SEARCH_MEMORY,
                            context_memory_bytes=CONTEXT_MEMORY, swap_bytes=0, served_p95_target_ms=400,
                            selection='First increasing probe budget reaching calibration target; no validation retuning'),
                preparation=dict(total_memory_bytes=PREPARATION_MEMORY, swap_bytes=0, reserve_bytes=RESERVE,
                                 residual='Existing materialization with matching successful receipt only',
                                 metadata='Audited base-tags builder, bounded 262144-row chunks; 4-byte/row disk scratch',
                                 oracle='oracle_filtered in oracle-filtered/; explicit SHA-verified truth.npz copy'),
                measurement='2x64 validation requests; served latency excludes client checks/fsync; closed-loop QPS includes them; pre-open eviction/open/calibration/audit/close excluded from validation interval; terminal cgroup peak includes eviction/open/audit/close',
                source_sha256={str(path): sha_file(path) for path in source_files()},
                native_library=dict(path=str(library), sha256=sha_file(library)), numpy_version=np.__version__)


def freeze(proof):
    """Seal the concrete panel and code/library hashes before any oracle work."""
    proof = Path(proof).absolute()
    proof.mkdir(parents=True, exist_ok=True)
    path = proof / 'protocol.json'
    value = protocol_value()
    if path.exists():
        require(json.loads(path.read_text()) == value, 'Existing protocol differs; preserve it and create a reviewed new attempt')
    else:
        require(not any((proof / name).exists() for name in ('preparation.json', 'metadata-ready.json', 'oracle-filtered')),
                'Cannot freeze a protocol after preparation/oracle has started')
        atomic(path, value)
    vectors, cases = panel()
    if (proof / 'cases.json').exists():
        require(json.loads((proof / 'cases.json').read_text()) == cases, 'Stored predicate panel differs')
    else:
        atomic(proof / 'cases.json', cases)
    if (proof / 'query-vectors.npy').exists():
        require(np.array_equal(np.load(proof / 'query-vectors.npy', allow_pickle=False), vectors), 'Stored query vectors differ')
    else:
        with (proof / 'query-vectors.npy').open('xb') as stream:
            np.save(stream, vectors, allow_pickle=False)
            stream.flush(); os.fsync(stream.fileno())
        syncdir(proof)
    return value


def verify_protocol(proof):
    value = json.loads((proof / 'protocol.json').read_text())
    require(value == protocol_value(), 'Protocol, source, query panel or native library changed')
    vectors, cases = panel()
    require(cases == json.loads((proof / 'cases.json').read_text()) and
            np.array_equal(vectors, np.load(proof / 'query-vectors.npy', allow_pickle=False)), 'Frozen panel changed')
    return value


def check_limits(*, preparation=False):
    observed = memory()
    cap = PREPARATION_MEMORY if preparation else SEARCH_MEMORY
    require(type(observed.get('memory.max')) is int and 0 < observed['memory.max'] <= cap,
            'An actual total cgroup cap <= ' + str(cap) + ' bytes is required')
    require(observed.get('memory.swap.max') == 0 and observed.get('memory.swap.current') == 0, 'Swap contract failed')
    events = observed.get('memory.events', {})
    require(all(key in events and events[key] == 0 for key in ('oom', 'oom_kill', 'oom_group_kill')), 'OOM counters missing or nonzero')
    require(type(observed.get('memory.peak')) is int and observed['memory.peak'] > 0, 'Cache-inclusive memory peak is unavailable')
    if not preparation:
        require(set(os.sched_getaffinity(0)) == {5}, 'Single-CPU search affinity must be exactly CPU5')
    return observed


def index_hashes(index):
    return {str(index / name): sha_file(index / name) for name in ('meta.txt', 'anchors.bin', 'offs.bin', 'scale.bin')}


def validate_residual(base, index, residual):
    receipt_path = residual / 'attempt.json'
    receipt = json.loads(receipt_path.read_text())
    require(receipt.get('status') == 'complete' and receipt.get('mode') == 'materialize' and
            receipt.get('count') == COUNT and receipt.get('dimensions') == DIMENSIONS, 'Residual lacks a complete matching1B receipt')
    require(receipt['inputs']['base']['path'] == str(base) and receipt['inputs']['index']['path'] == str(index),
            'Residual belongs to other inputs')
    require(sha_file(residual / 'residual.meta') == receipt['residual_meta_sha256'], 'Residual metadata changed')
    hashes = index_hashes(index)
    for path, digest in hashes.items():
        require(receipt['inputs']['index']['files'][Path(path).name]['sha256'] == digest,
                'Index artifact differs from residual materialization receipt: ' + path)
    for current, expected in ((identity(base), receipt['inputs']['base']),
                              (identity(residual / 'res512.bin'), receipt['output_identity'])):
        require(all(current[key] == expected[key] for key in ('device', 'inode', 'size', 'mtime_ns', 'ctime_ns')),
                'Residual source/output identity changed')
    return dict(receipt_sha256=sha_file(receipt_path), base_identity=identity(base),
                residual_identity=identity(residual / 'res512.bin'), index_sha256=hashes)


def same_identity(path, expected):
    """The audited tags builder records stat fields without a redundant path."""
    current = identity(Path(path))
    return all(current[key] == expected[key] for key in ('device', 'inode', 'size', 'mtime_ns', 'ctime_ns'))


def metadata_sources(data, count):
    """Generate bounded synthetic columns, never reusing an existing output."""
    require(shutil.disk_usage(data).free >= RESERVE + count * 13, 'Metadata columns would consume the disk reserve')
    paths = {name: data / name for name in ('category.u32', 'date.i64', 'present.u8')}
    digests = {name: hashlib.sha256() for name in paths}
    streams = {}
    try:
        for name, path in paths.items():
            streams[name] = path.open('xb', buffering=0)
        for first in range(0, count, 262144):
            for name, array in zip(paths, metadata(first, min(262144, count - first))):
                raw = array.tobytes()
                require(streams[name].write(raw) == len(raw), 'Short metadata column write')
                digests[name].update(raw)
        for stream in streams.values():
            os.fsync(stream.fileno())
            os.posix_fadvise(stream.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
    finally:
        for stream in streams.values():
            stream.close()
    return paths, {name: digest.hexdigest() for name, digest in digests.items()}


def copy_truth(proof, result):
    source, destination = proof / 'oracle-filtered/truth.npz', proof / 'truth.npz'
    expected = result['artifact_sha256']
    require(result.get('status') == 'complete' and sha_file(source) == expected, 'Incomplete or changed exact oracle')
    if destination.exists():
        require(sha_file(destination) == expected, 'Existing copied truth differs; no overwrite allowed')
    else:
        temporary = proof / ('truth.npz.copy-' + str(time.time_ns()))
        with source.open('rb') as incoming, temporary.open('xb') as outgoing:
            shutil.copyfileobj(incoming, outgoing, 1024 * 1024)
            outgoing.flush(); os.fsync(outgoing.fileno())
        require(sha_file(temporary) == expected, 'Truth copy checksum mismatch')
        os.link(temporary, destination)  # Atomic no-replace publication.
        temporary.unlink(); syncdir(proof)
    value = dict(source=str(source), destination=str(destination), sha256=expected, copied_explicitly=True)
    if (proof / 'oracle-copy.json').exists():
        require(json.loads((proof / 'oracle-copy.json').read_text()) == value, 'Oracle copy receipt changed')
    else:
        atomic(proof / 'oracle-copy.json', value)
    return value


def setup(base, index, proof, data, residual_existing, *, resume=False):
    require(residual_existing is not None, 'Existing residual is mandatory; this evaluator never materializes a replacement')
    base, index, residual = (Path(path).resolve(strict=True) for path in (base, index, residual_existing))
    proof, data = Path(proof).absolute(), Path(data).absolute()
    require(proof != data and not proof.is_relative_to(data) and not data.is_relative_to(proof), 'Proof and data directories must be separate')
    check_limits(preparation=True)
    with base.open('rb') as stream:
        require(struct.unpack('<II', stream.read(8)) == (COUNT, DIMENSIONS), 'This evaluator requires the real1B96d corpus')
    require(base.stat().st_size == 8 + COUNT * DIMENSIONS * 2, 'Truncated served base')
    freeze(proof)
    with (proof / 'prepare.lock').open('a+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if (proof / 'preparation.json').exists():
            require(resume, 'Completed preparation exists; reuse requires explicit --resume')
            if not (proof / 'binding.json').exists():
                bind(proof)
            verify_binding(proof)
            return json.loads((proof / 'preparation.json').read_text())
        started = time.monotonic()
        inputs = validate_residual(base, index, residual)
        ready_path = proof / 'metadata-ready.json'
        if ready_path.exists():
            require(resume, 'Metadata preparation exists; resume must be explicit')
            ready = json.loads(ready_path.read_text())
            require(ready['inputs'] == inputs and ready['data'] == str(data), 'Prepared metadata inputs changed')
            require(same_identity(ready['metadata']['output'], ready['metadata']['output_identity']), 'Prepared base-tags changed')
        else:
            require(not resume, 'No durable metadata-ready receipt exists; preserve interrupted outputs and use a new reviewed attempt')
            require(not data.exists() or not any(data.iterdir()), 'Private data directory is not empty')
            data.mkdir(parents=True, exist_ok=True)
            live = data / 'live'
            with native_index()(index, base, residual_dir=residual, live_dir=live,
                                ordered_fields={'published_at': 'timestamp'}, auto_pack_bytes=0):
                pass
            paths, digests = metadata_sources(data, COUNT)
            spec = importlib.util.spec_from_file_location('billion1b_base_tags', TAG_BUILDER)
            builder = importlib.util.module_from_spec(spec); spec.loader.exec_module(builder)
            builder.MAX_GROUPED_BYTES = max(builder.MAX_GROUPED_BYTES, COUNT * 4)
            build = builder.build(live_dir=live, work_dir=data / 'metadata-proof', category=paths['category.u32'],
                                  dates=paths['date.i64'], presence=paths['present.u8'],
                                  expected_hashes={'category': digests['category.u32'], 'dates': digests['date.i64'],
                                                   'presence': digests['present.u8']}, block_rows=262144,
                                  disk_reserve_bytes=RESERVE)
            ready = dict(status='complete', inputs=inputs, data=str(data), live=str(live), metadata=build,
                         metadata_source_sha256=digests, elapsed_seconds=time.monotonic() - started,
                         protocol_sha256=sha_file(proof / 'protocol.json'))
            atomic(ready_path, ready)
        verify_protocol(proof)
        require(ready['protocol_sha256'] == sha_file(proof / 'protocol.json'), 'Metadata protocol binding changed')
        vectors, cases = panel()
        oracle_dir = proof / 'oracle-filtered'
        exact = filtered_oracle(base, vectors, cases, oracle_dir, chunk_rows=32768, checkpoint_chunks=32,
                                top_k=TOP_K, resume=resume and oracle_dir.exists())
        copied = copy_truth(proof, exact)
        require(validate_residual(base, index, residual) == inputs, 'Preparation inputs changed during oracle')
        verify_protocol(proof)
        check_limits(preparation=True)
        info = dict(status='complete', scope=SCOPE, count=COUNT, dimensions=DIMENSIONS, base=str(base), index=str(index),
                    residual=str(residual), live=ready['live'], base_identity=inputs['base_identity'],
                    query_source_identity=identity(QUERY_SOURCE), metadata=ready['metadata'],
                    metadata_source_sha256=ready['metadata_source_sha256'], oracle=exact, oracle_copy=copied,
                    protocol_sha256=sha_file(proof / 'protocol.json'), metadata_ready_sha256=sha_file(ready_path),
                    elapsed_this_invocation_seconds=time.monotonic() - started, memory=memory())
        atomic(proof / 'preparation.json', info)
        bind(proof)
        return info


def bind(proof):
    proof = Path(proof).absolute()
    verify_protocol(proof)
    report = json.loads((proof / 'preparation.json').read_text())
    require(identity(Path(report['base'])) == report['base_identity'], 'Base changed since preparation')
    require(sha_file(proof / 'truth.npz') == report['oracle']['artifact_sha256'] == sha_file(proof / 'oracle-filtered/truth.npz'),
            'Exact truth or explicit copy changed')
    index, residual, live = map(Path, (report['index'], report['residual'], report['live']))
    require(sha_file(live / 'base-tags.bin') == report['metadata']['sha256'], 'Base tags differ from their builder SHA')
    small = [proof / name for name in ('protocol.json', 'preparation.json', 'metadata-ready.json', 'cases.json',
             'query-vectors.npy', 'truth.npz', 'oracle-copy.json', 'oracle-filtered/oracle.json', 'oracle-filtered/oracle-contract.json')]
    small += [index / name for name in ('meta.txt', 'anchors.bin', 'offs.bin', 'scale.bin')]
    small += [residual / 'residual.meta', residual / 'attempt.json', live / 'ordered-fields.json', live / 'live.log']
    value = dict(small_sha256={str(path): sha_file(path) for path in small},
                 large_identities={str(path): identity(path) for path in (Path(report['base']), residual / 'res512.bin', live / 'base-tags.bin')},
                 note='Large payload identities bound after verified preparation; only explicitly listed artifacts have full SHA256 here')
    path = proof / 'binding.json'
    if path.exists():
        require(json.loads(path.read_text()) == value, 'Binding changed')
    else:
        atomic(path, value)
    return value


def verify_binding(proof):
    verify_protocol(proof)
    binding = json.loads((proof / 'binding.json').read_text())
    for path, digest in binding['small_sha256'].items():
        require(sha_file(path) == digest, 'Bound artifact changed: ' + path)
    for path, expected in binding['large_identities'].items():
        require(identity(Path(path)) == expected, 'Large payload identity changed: ' + path)
    return binding


def served_files(preparation):
    index, residual, live = map(Path, (preparation['index'], preparation['residual'], preparation['live']))
    return [Path(preparation['base'])] + [index / name for name in ('meta.txt', 'anchors.bin', 'offs.bin', 'scale.bin')] + [
        residual / 'residual.meta', residual / 'res512.bin', live / 'base-tags.bin', live / 'live.log', live / 'ordered-fields.json']


def reader_guard(paths):
    """Inspect accessible processes; mincore independently certifies empty initial cache."""
    group = next(row.split(':', 2)[2] for row in Path('/proc/self/cgroup').read_text().splitlines() if row.startswith('0:'))
    request = dict(paths=[str(path.resolve(strict=True)) for path in paths], parent_pid=os.getpid(), parent_cgroup=group)
    completed = subprocess.run(['/usr/bin/python3', '-I', str(WORK / 'cache_reader_guard.py')],
                               input=json.dumps(request), capture_output=True, text=True, timeout=60)
    require(completed.returncode == 0, 'Read-only reader guard failed: ' + completed.stderr.strip())
    result = json.loads(completed.stdout)
    require(result.get('cgroup') == group and result.get('uid') == os.getuid(), 'Guard UID/cgroup contract differs')
    require(result.get('status') == 'complete' and result.get('readers') == [],
            'Concurrent reader/mapping of served files: ' + json.dumps(result.get('readers'), sort_keys=True))
    require(result.get('campaign_jobs') == [], 'Concurrent named Fission/benchmark workers: ' + json.dumps(result.get('campaign_jobs'), sort_keys=True))
    require(not any('cgroup' in row['denied'] and row['uid'] == os.getuid() for row in result['inaccessible_processes']),
            'Cannot inspect another campaign-owner process cgroup')
    return result


def resident_pages(path, *, window_bytes=1024 * 1024 * 1024):
    """mincore over PROT_NONE windows; does not fault or read file payloads."""
    import ctypes as C
    libc = C.CDLL(None, use_errno=True)
    libc.mmap.argtypes = [C.c_void_p, C.c_size_t, C.c_int, C.c_int, C.c_int, C.c_longlong]
    libc.mmap.restype = C.c_void_p
    libc.mincore.argtypes = [C.c_void_p, C.c_size_t, C.c_void_p]; libc.mincore.restype = C.c_int
    libc.munmap.argtypes = [C.c_void_p, C.c_size_t]; libc.munmap.restype = C.c_int
    page_size = os.sysconf('SC_PAGE_SIZE')
    require(window_bytes > 0 and window_bytes % page_size == 0, 'mincore window must be page aligned')
    size, resident, pages = path.stat().st_size, 0, 0
    with path.open('rb', buffering=0) as source:
        for offset in range(0, size, window_bytes):
            length = min(window_bytes, size - offset)
            count = (length + page_size - 1) // page_size
            address = libc.mmap(None, length, 0, 2, source.fileno(), offset)  # PROT_NONE, MAP_PRIVATE.
            if address == C.c_void_p(-1).value:
                raise OSError(C.get_errno(), 'mmap for mincore failed')
            try:
                bits = (C.c_ubyte * count)()
                if libc.mincore(address, length, bits):
                    raise OSError(C.get_errno(), 'mincore failed')
                resident += int(np.count_nonzero(np.frombuffer(bits, dtype='u1') & 1))
                pages += count
            finally:
                if libc.munmap(address, length):
                    raise OSError(C.get_errno(), 'munmap after mincore failed')
    return dict(file_bytes=size, pages=pages, resident_pages=resident, page_size=page_size,
                resident_page_bytes=resident * page_size, window_bytes=window_bytes, payload_read=False)


def evict_before_open(preparation, output):
    """Move served-file cache ownership into the fresh measurement cgroup."""
    paths = served_files(preparation)
    before = {str(path): identity(path) for path in paths}
    began = time.monotonic()
    proof = dict(status='running', method='fsync readonly FD then POSIX_FADV_DONTNEED, targeted served files only',
                 served_timer_excludes_this_phase=True, measurement_cgroup_includes_this_phase=True, files=[])
    try:
        proof['readers_before'] = reader_guard(paths)
        for path in paths:
            proof['current_file'] = str(path)
            row = dict(path=str(path), before=resident_pages(path))
            with path.open('rb', buffering=0) as stream:
                os.fsync(stream.fileno())
                os.posix_fadvise(stream.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
            row['after'] = resident_pages(path)
            proof['files'].append(row)
            require(row['after']['resident_pages'] == 0, 'Served file remains resident after targeted eviction: ' + str(path))
        proof['readers_after'] = reader_guard(paths)
        proof['current_file'] = None
        require({str(path): identity(path) for path in paths} == before, 'Served file identity changed during cache admission')
        proof.update(status='complete', elapsed_seconds=time.monotonic() - began, memory=check_limits())
    except BaseException as exc:
        proof.update(status='failed', error=repr(exc), elapsed_seconds=time.monotonic() - began, memory=memory())
        raise
    finally:
        atomic(output / 'pre-open-eviction.json', proof)
    return proof


def histogram(values):
    values = sorted(map(float, values))
    return dict(count=len(values), median=statistics.median(values), p95=values[math.ceil(.95 * len(values)) - 1], maximum=values[-1])


def validate_hits(ids, scores, stats, case, eligible, probes):
    ids, scores = list(map(int, ids)), list(map(float, scores))
    require(len(ids) == len(scores) == TOP_K and len(set(ids)) == TOP_K and all(0 <= doc < COUNT for doc in ids), 'Invalid top10 IDs')
    require(np.isfinite(scores).all() and all(a >= b for a, b in zip(scores, scores[1:])), 'Invalid or unsorted scores')
    doc = np.asarray(ids, dtype=np.uint64)
    category = ((doc * np.uint64(2654435761) >> np.uint64(31)) & np.uint64(1))
    dates = EPOCH + ((doc * np.uint64(11400714819323198485) >> np.uint64(32)) % np.uint64(365)).astype('<i8') * DAY
    require(np.all((category == case['category']) & (doc % 11 != 0) & (dates >= case['lower']) & (dates < case['upper'])), 'Filter mismatch')
    snapshot = stats.get('snapshot', {})
    require(snapshot.get('count') == COUNT and snapshot.get('deleted_count') == 0 and
            snapshot.get('filter_cardinality') == int(eligible), 'Native snapshot/filter cardinality differs from exact oracle')
    require(stats.get('probes') == probes and stats.get('budget_limited') is False and
            stats.get('deadline_exceeded') is False and type(stats.get('entries')) is int and stats['entries'] >= TOP_K,
            'Native search budget/candidate evidence differs')
    return ids, scores


def score_audit(base, vectors, cases, rows):
    maximum_error = 0.
    positions = {case['query_id']: i for i, case in enumerate(cases)}
    with base.open('rb', buffering=0) as source:
        for row in rows:
            raw = b''.join(os.pread(source.fileno(), DIMENSIONS * 2, 8 + doc * DIMENSIONS * 2) for doc in row['ids'])
            require(len(raw) == TOP_K * DIMENSIONS * 2, 'Short score-audit read')
            values = np.frombuffer(raw, '<f2').reshape(TOP_K, DIMENSIONS).astype('float64')
            values /= np.sqrt(np.einsum('ij,ij->i', values, values))[:, None]
            vector = vectors[positions[row['query_id']]].astype('float64'); vector /= np.linalg.norm(vector)
            exact = np.einsum('ij,j->i', values, vector, optimize=False)
            maximum_error = max(maximum_error, float(np.max(np.abs(exact - np.asarray(row['scores'])))))
    require(maximum_error <= 2e-6, 'Served cosine score differs from independently reread FP16 rows: ' + str(maximum_error))
    return maximum_error


def measure(proof, output):
    proof, output = Path(proof).absolute(), Path(output).absolute()
    check_limits()
    verify_binding(proof)
    preparation = json.loads((proof / 'preparation.json').read_text())
    require(preparation['count'] == COUNT and preparation['dimensions'] == DIMENSIONS, 'Not the1B96d preparation')
    output.mkdir(parents=True, exist_ok=False)
    atomic(output / 'measurement-contract.json', dict(protocol_sha256=sha_file(proof / 'protocol.json'),
        binding_sha256=sha_file(proof / 'binding.json'), script_sha256=sha_file(__file__),
        native_library_sha256=sha_file(library_path()), scope=SCOPE,
        cache_regime='Targeted pre-open eviction in the fresh cgroup, then calibration and two retained passes without intervening eviction',
        affinity=sorted(os.sched_getaffinity(0)), memory=memory()))
    cases = json.loads((proof / 'cases.json').read_text())
    vectors = np.load(proof / 'query-vectors.npy', allow_pickle=False)
    with np.load(proof / 'truth.npz', allow_pickle=False) as truth_file:
        truth, eligible = truth_file['ids'].copy(), truth_file['eligible'].copy()
    require(truth.shape == (128, TOP_K) and eligible.shape == (128,) and np.all(eligible >= TOP_K), 'Invalid exact truth shape')
    index = None
    calibrations, calibration_rows, rows = [], [], []
    chosen, report, error = None, None, None
    try:
        eviction = evict_before_open(preparation, output)
        opened = time.monotonic()
        index = native_index()(preparation['index'], preparation['base'], residual_dir=preparation['residual'],
                               live_dir=preparation['live'], ordered_fields={'published_at': 'timestamp'}, auto_pack_bytes=0)
        require(index.dim == DIMENSIONS and index.count == COUNT and index.anchor_count >= max(PROBES), 'Native corpus/anchor count differs')
        open_seconds = time.monotonic() - opened
        with (output / 'calibration.jsonl').open('x') as raw:
            for probes in PROBES:
                current = []
                with index.context(nprobe=probes, rerank=RERANK, threads=1, memory_bytes=CONTEXT_MEMORY) as query:
                    query.residual_io(direct=True)
                    for i in range(CALIBRATION_COUNT):
                        start = time.perf_counter(); ids, scores, stats = query.search(vectors[i], where=cases[i]['where'])
                        ms = (time.perf_counter() - start) * 1000
                        ids, scores = validate_hits(ids, scores, stats, cases[i], eligible[i], probes)
                        row = dict(nprobe=probes, query_id=cases[i]['query_id'], ids=ids, scores=scores, served_ms=ms,
                                   recall=len(set(ids) & set(map(int, truth[i]))) / TOP_K, stats=stats)
                        current.append(row); calibration_rows.append(row)
                        raw.write(json.dumps(row, allow_nan=False) + '\n'); raw.flush(); os.fsync(raw.fileno())
                result = dict(nprobe=probes, rerank=RERANK, recall=float(np.mean([row['recall'] for row in current])),
                              latency_ms=histogram([row['served_ms'] for row in current]))
                calibrations.append(result)
                atomic(output / 'calibration-progress.json', dict(calibrations=calibrations, validation_seen=False))
                if result['recall'] >= CALIBRATION_TARGET:
                    chosen = result
                    break
        if chosen is None:
            report = dict(status='calibration_target_failed', validation_measurements=0, calibration_target=CALIBRATION_TARGET)
        else:
            atomic(output / 'frozen.json', dict(chosen=chosen, calibrations=calibrations, validation_seen=False,
                                               protocol_sha256=sha_file(proof / 'protocol.json')))
            with (output / 'queries.jsonl').open('x') as raw, index.context(nprobe=chosen['nprobe'], rerank=RERANK,
                    threads=1, memory_bytes=CONTEXT_MEMORY) as query:
                query.residual_io(direct=True)
                validation_started = time.perf_counter()
                for repeat in range(REPEATS):
                    for i in range(CALIBRATION_COUNT, CALIBRATION_COUNT + VALIDATION_COUNT):
                        start = time.perf_counter(); ids, scores, stats = query.search(vectors[i], where=cases[i]['where'])
                        ms = (time.perf_counter() - start) * 1000
                        ids, scores = validate_hits(ids, scores, stats, cases[i], eligible[i], chosen['nprobe'])
                        row = dict(repeat=repeat, query_id=cases[i]['query_id'], ids=ids, scores=scores, served_ms=ms,
                                   recall=len(set(ids) & set(map(int, truth[i]))) / TOP_K, stats=stats)
                        if repeat:
                            previous = rows[i - CALIBRATION_COUNT]
                            require(all(row[key] == previous[key] for key in ('query_id', 'ids', 'scores', 'recall')) and
                                    row['stats']['entries'] == previous['stats']['entries'], 'Retained passes differ in IDs, scores or candidate count')
                        rows.append(row); raw.write(json.dumps(row, allow_nan=False) + '\n')
                        raw.flush(); os.fsync(raw.fileno())
                validation_seconds = time.perf_counter() - validation_started
            recall = float(np.mean([row['recall'] for row in rows]))
            report = dict(status='complete', validation_queries=64, validation_measurements=len(rows), recall=recall,
                          validation_target=VALIDATION_TARGET, validation_target_met=recall >= VALIDATION_TARGET,
                          served_ms=histogram([row['served_ms'] for row in rows]),
                          passes=[dict(repeat=repeat, served_ms=histogram([r['served_ms'] for r in rows if r['repeat'] == repeat]),
                                       recall=float(np.mean([r['recall'] for r in rows if r['repeat'] == repeat]))) for repeat in range(REPEATS)],
                          retained_ids_scores_candidates_identical=True)
            report['closed_loop'] = dict(requests=len(rows), elapsed_seconds=validation_seconds,
                                         qps=len(rows) / validation_seconds,
                                         includes='128 sequential searches, client validation, raw JSON serialization, flush and fsync',
                                         excludes='Opening, query-context creation, calibration, score audit and close',
                                         limitation='Observed single-client closed-loop validation rate, not ingestion or multi-client capacity')
            report['served_p95_target_ms'] = 400
            report['served_p95_target_met'] = report['served_ms']['p95'] <= 400
        # Audit only after all served timings, so reference reads cannot warm a later request.
        report['score_max_absolute_error'] = score_audit(Path(preparation['base']), vectors, cases, calibration_rows + rows)
        report.update(scope=SCOPE, count=COUNT, dimensions=DIMENSIONS, chosen=chosen, calibrations=calibrations,
                      open_seconds=open_seconds, cache_regime='retained_after_calibration', affinity=sorted(os.sched_getaffinity(0)),
                      pre_open_eviction_seconds=eviction['elapsed_seconds'],
                      hardware_scope='GB10, USB SSD dataset/index, single-thread capacity test; no distributed or multi-client capacity claim')
    except BaseException as exc:
        error = exc
        report = dict(status='failed', error=repr(exc), scope=SCOPE, validation_measurements=len(rows), calibrations=calibrations)
    finally:
        try:
            if index is not None:
                index.close()
            verify_binding(proof)
            check_limits()
        except BaseException as exc:
            if error is None:
                error = exc
            report = dict(status='failed', error=repr(error), terminal_error=repr(exc), scope=SCOPE,
                          validation_measurements=len(rows), calibrations=calibrations)
        if report is not None:
            report['memory'] = memory()
            atomic(output / 'terminal-memory.json', report['memory'])
            report['memory_includes_open_audit_and_close'] = True
            atomic(output / 'report.json', report)
    if error is not None:
        raise error
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('freeze', 'prepare', 'bind', 'measure'))
    parser.add_argument('--proof', type=Path, required=True)
    parser.add_argument('--base', type=Path); parser.add_argument('--index', type=Path)
    parser.add_argument('--data', type=Path); parser.add_argument('--residual-existing', type=Path)
    parser.add_argument('--output', type=Path); parser.add_argument('--resume', action='store_true')
    args = parser.parse_args()
    required = {'prepare': ('base', 'index', 'data', 'residual_existing'), 'measure': ('output',)}.get(args.mode, ())
    for name in required:
        if getattr(args, name) is None:
            parser.error('--' + name.replace('_', '-') + ' is required for ' + args.mode)
    if args.resume and args.mode != 'prepare':
        parser.error('--resume applies only to explicit preparation/oracle reuse')
    result = (freeze(args.proof) if args.mode == 'freeze' else bind(args.proof) if args.mode == 'bind' else
              setup(args.base, args.index, args.proof, args.data, args.residual_existing, resume=args.resume)
              if args.mode == 'prepare' else measure(args.proof, args.output))
    print(json.dumps(result, allow_nan=False))


if __name__ == '__main__':
    main()
