"""Sealed a7 in-place dense intersection for root-controlled preparation."""
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import statistics
import struct
import sys
import time

import numpy as np

WORK = Path(__file__).resolve().parent
ROOT = WORK.parents[2]
BILLION = ROOT / 'work/production-scale-20261206/billion'
USB_PROOF = BILLION / 'full1b-evaluation-a1'
USB_MEASURE = BILLION / 'full1b-measure-20261210-a1'
USB_LAUNCH = BILLION / 'full1b-launch-20261210-a1'
TARGET = Path('/home/chatelet/fission-production-scale-20261210/deep1b')
PRIOR_WORK = ROOT / 'work/production-scale-20261211/nvme-filtering'
PRIOR_PREPARATION = PRIOR_WORK / 'preparation-a1'
PRIOR_CAMPAIGN = PRIOR_WORK / 'campaign-a1'
A5_WORK = ROOT / 'work/production-scale-20261211/nvme-filtering-a5'
A5_LIBRARY_SHA = '33fea6062cb5d3b907de01bcb0bf8b0e3cb1888d4183c9902d87f44f5f41a7e3'
OLD_LIBRARY = ROOT / 'work/production-scale-20261210/filtering/native-a2/libfissiondb_anchor.so'
OLD_SHA = '96a461c8b749d87157e63d96a4f79789a438195a95336062d251be3af124608a'
EVALUATOR_SHA = 'dac1a6e92ad5dc4be9553fbf076b3919acf4937ec6acb7b0e46b9daca9019297'
PROTOCOL_SHA = 'a3fca449305ee92649382e29735490a6fbd4af87635ff34f3e43f3128d288884'
BANK_ORDER = ('old', 'new', 'new', 'old')
ORDER = ('new', 'new')
RUN_PASS_INDICES = (1, 2)
REUSED_A_INDICES = (0, 3)
COMPARISON = 'noninterleaved_reused_A_baseline'
NPROBE, RERANK, TOP_K = 2048, 400, 10
CPU_AFFINITY, CPU_QUOTA_PERCENT, RANK_THREADS = (5, 6, 7, 8), 400, 4
RANK_THREADS_API = 'anchor_index_experimental_ordered_rank_threads'
RANK_PARALLEL_FIELDS = ('version','configured_threads','actual_max_threads','blocks_evaluated')
TOTAL_MEMORY, RESERVE = 4_000_000_000, 48_000_000_000
CONTEXT_MEMORY = 2_500_000_000  # Inclusive of index-owned resident ordered-rank storage.
A7_CONFIGURATION_READY = True
CACHE_BUDGET = 268_435_456
ORDERED_RANK_PATH = TARGET / 'ordered-rank-published_at-a5.bin'
ORDERED_RANK_BUILDER_PROOF = ROOT / 'work/production-scale-20261211/filtering/builder-a5/report.json'
ORDERED_RANK_SHA = 'd01ba137133068896f71c3162ce8e6420085cce709e67b279eeab6a0b7b2cf83'
ORDERED_RANK_MAX_SHARED_BYTES = 1_500_000_000
ORDERED_RANK_FIELDS = ('version', 'shared_bytes', 'eligible_groups', 'accelerated_groups',
                       'fallback_groups', 'blocks_scanned', 'logical_plane_bytes_upper_bound', 'compile_ns',
                       'evaluate_ns', 'predicate_cardinality', 'open_verify_ns', 'intervals_before_merge')
FUSION_SCRATCH_CAP = 268_435_456
FUSION_FIELDS = ('version', 'scratch_cap_bytes', 'scratch_peak_bytes', 'fused_groups',
                 'fallback_groups', 'array_values_visited', 'bitset_words_visited', 'fusion_ns')
CACHE_FIELDS = ('version', 'budget_bytes', 'owned_bytes_after', 'hits', 'misses', 'evictions',
                'uncached_fallbacks', 'payload_bytes_read', 'admitted_bytes', 'lookup_wait_ns', 'load_ns', 'lazy_union_ns')
RUNTIME = ('base.f16bin', 'index/meta.txt', 'index/anchors.bin', 'index/offs.bin', 'index/scale.bin',
           'residual/residual.meta', 'residual/res512.bin', 'live/base-tags.bin', 'live/live.log', 'live/ordered-fields.json')
MASK_FIELDS = ('owned_bytes', 'mask_queries', 'budget_fallback_filtered_queries', 'unfiltered_queries',
               'mask_checked_entries', 'roaring_checked_entries', 'build_ns', 'last_selected_frozen', 'required_bytes')
PROFILE_FIELDS = ('version', 'total_filter_ns', 'base_payload_requests', 'base_payload_reads', 'base_payload_bytes',
                  'base_read_ns', 'base_integrity_ns', 'base_decode_ns', 'base_union_ns', 'metadata_exclude_ns',
                  'live_union_ns', 'group_intersection_ns', 'alias_skips', 'dedup_peak_bytes', 'dedup_fallback_groups',
                  'mask_export_ns', 'override_clear_ns', 'mask_selected_before_overrides', 'mask_overrides_removed',
                  'mask_containers_exported')


def require(value, message):
    if not value:
        raise ValueError(message)


def require_a7_configuration():
    require(A7_CONFIGURATION_READY and type(CONTEXT_MEMORY) is int and CONTEXT_MEMORY > 0 and
            type(ORDERED_RANK_MAX_SHARED_BYTES) is int and 0 < ORDERED_RANK_MAX_SHARED_BYTES <= CONTEXT_MEMORY and
            isinstance(RANK_THREADS_API, str) and RANK_THREADS_API.startswith('anchor_'),
            'A7 configuration pending: confirm rank thread API/library PASS before preparation or launch')


def read(path):
    return json.loads(Path(path).read_text())


def sha(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for data in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(data)
    return digest.hexdigest()


def identity(path):
    path = Path(path); stat = path.stat()
    return dict(path=str(path), device=stat.st_dev, inode=stat.st_ino, size=stat.st_size,
                mtime_ns=stat.st_mtime_ns, ctime_ns=stat.st_ctime_ns, nlink=stat.st_nlink)


def same_stat(path, expected, *, include_nlink=False):
    current = identity(path)
    keys = ('device', 'inode', 'size', 'mtime_ns', 'ctime_ns') + (('nlink',) if include_nlink else ())
    return all(current[k] == expected[k] for k in keys)


def available_bytes(path):
    value = os.statvfs(path)
    return value.f_bavail * value.f_frsize


def syncdir(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def durable_mkdir(path):
    path = Path(path)
    if not path.parent.exists():
        durable_mkdir(path.parent)
    path.mkdir()
    syncdir(path); syncdir(path.parent)


def save(path, value, *, replace=False):
    path = Path(path)
    require(replace or not path.exists(), 'Refusing to overwrite proof: ' + str(path))
    temporary = path.with_name(path.name + '.tmp-' + str(os.getpid()))
    with temporary.open('x') as stream:
        json.dump(value, stream, indent=2, allow_nan=False); stream.write('\n'); stream.flush(); os.fsync(stream.fileno())
    os.replace(temporary, path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def baseline():
    require(sha(USB_PROOF / 'protocol.json') == PROTOCOL_SHA, 'USB protocol changed')
    require(sha(BILLION / 'evaluate1b.py') == EVALUATOR_SHA, 'Sealed helper changed')
    protocol = read(USB_PROOF / 'protocol.json')
    require(np.__version__ == protocol['numpy_version'], 'NumPy version changed from baseline')
    binding = read(USB_PROOF / 'binding.json')
    for path, digest in binding['small_sha256'].items():
        if Path(path).is_relative_to(USB_PROOF):
            require(sha(path) == digest, 'Original panel/oracle preparation proof changed: ' + path)
    for path, digest in protocol['source_sha256'].items():
        require(sha(path) == digest, 'Sealed helper dependency changed: ' + path)
    audit = read(USB_LAUNCH / 'audit.json')
    require(audit['status'] == 'raw_measurements_audited_terminal_binding_failed' and audit['protocol_pass'] is False,
            'USB baseline diagnostic not audited')
    for path, digest in audit['hashes'].items():
        require(sha(path) == digest, 'Audited USB evidence changed: ' + path)
    require(read(USB_MEASURE / 'frozen.json')['chosen']['nprobe'] == NPROBE, 'USB selected probes differ')
    return protocol


def helpers():
    require(sha(BILLION / 'evaluate1b.py') == EVALUATOR_SHA, 'Sealed helper changed')
    sys.path.insert(0, str(BILLION))
    spec = importlib.util.spec_from_file_location('nvme_sealed_helpers', BILLION / 'evaluate1b.py')
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    return module


def limits(helper, *, search):
    # The historical helper fixes search affinity to CPU5. Keep its memory,
    # swap/OOM checks, then enforce the explicit a7 four-core search contract.
    value = helper.check_limits(preparation=True)
    group = next(row.split(':', 2)[2] for row in Path('/proc/self/cgroup').read_text().splitlines() if row.startswith('0:'))
    path = Path('/sys/fs/cgroup') / group.lstrip('/')
    extra = {name: (path / name).read_text().strip() for name in ('cpu.max', 'memory.high', 'cgroup.procs')}
    require(extra['cgroup.procs'].split() == [str(os.getpid())], 'Worker cgroup contains another process')
    if search:
        require(TOTAL_MEMORY - os.sysconf('SC_PAGE_SIZE') < value['memory.max'] <= TOTAL_MEMORY, 'Search total-memory cap differs from4GB')
        quota, period = extra['cpu.max'].split()
        require(quota != 'max' and int(quota) == 4 * int(period), 'CPU quota is not400%')
        require(tuple(sorted(os.sched_getaffinity(0))) == CPU_AFFINITY, 'A7 affinity must be CPUs5,6,7,8')
        require(extra['memory.high'] == 'max' or int(extra['memory.high']) >= value['memory.max'], 'MemoryHigh is below total cap')
    return dict(memory=value, cgroup=group, controls=extra, affinity=sorted(os.sched_getaffinity(0)))


def sources():
    return list(WORK.glob('*.py')) + list((ROOT / 'scripts/fissiondb').glob('*.py')) + [ROOT / 'experiments/ordered_rank/format.h']


def verify_sources(contract):
    for path, digest in contract['source_sha256'].items():
        require(sha(path) == digest, 'Frozen comparison source changed: ' + path)
    for label, item in contract['libraries'].items():
        require(sha(item['path']) == item['sha256'], 'Frozen native library changed: ' + label)
    for path, digest in contract['proof_sha256'].items():
        require(sha(path) == digest, 'Frozen supporting proof changed: ' + path)


def verify_binding(binding):
    for path, digest in binding['small_sha256'].items():
        require(Path(path).stat().st_size <= 1024 * 1024, 'Unexpected large rehash: ' + path)
        require(sha(path) == digest, 'Runtime small artifact changed: ' + path)
    for path, expected in binding['identities'].items():
        require(identity(path) == expected, 'Runtime identity changed: ' + path)
    for path, expected in binding.get('journal_identities', {}).items():
        current = identity(path)
        require(all(current[k] == expected[k] for k in ('path', 'device', 'inode', 'size', 'nlink')) and
                current['size'] == 64, 'Private journal allocation changed: ' + path)


def runtime(target, live):
    target, live = Path(target), Path(live)
    return dict(base=str(target / 'base.f16bin'), index=str(target / 'index'), residual=str(target / 'residual'), live=str(live))


def served_files(helper, preparation, ordered_rank=None):
    paths = list(helper.served_files(preparation))
    if ordered_rank is not None:
        paths.append(Path(ordered_rank['path']))
    return paths


def evict_before_open(helper, preparation, output, ordered_rank):
    """Historical targeted admission extended to include the sealed BSI sidecar."""
    paths = served_files(helper, preparation, ordered_rank)
    before = {str(path): identity(path) for path in paths}
    began = time.monotonic()
    proof = dict(status='running', method='fsync readonly FD then POSIX_FADV_DONTNEED, targeted served files including ordered-rank sidecar',
                 served_timer_excludes_this_phase=True, measurement_cgroup_includes_this_phase=True, files=[])
    try:
        proof['readers_before'] = helper.reader_guard(paths)
        for path in paths:
            proof['current_file'] = str(path)
            row = dict(path=str(path), before=helper.resident_pages(path))
            with path.open('rb', buffering=0) as stream:
                os.fsync(stream.fileno())
                os.posix_fadvise(stream.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
            row['after'] = helper.resident_pages(path)
            proof['files'].append(row)
            require(row['after']['resident_pages'] == 0, 'Served file remains resident after targeted eviction: ' + str(path))
        proof['readers_after'] = helper.reader_guard(paths)
        proof['current_file'] = None
        require({str(path): identity(path) for path in paths} == before, 'Served file identity changed during cache admission')
        proof.update(status='complete', elapsed_seconds=time.monotonic() - began, memory=limits(helper,search=True)['memory'])
    except BaseException as exc:
        proof.update(status='failed', error=repr(exc), elapsed_seconds=time.monotonic() - began, memory=helper.memory())
        raise
    finally:
        save(Path(output) / 'pre-open-eviction.json', proof)
    return proof


def header_state(live):
    live = Path(live)
    require((live / 'live.log').stat().st_size == 64, 'Live journal has records or a malformed header')
    raw = (live / 'live.log').read_bytes()
    require(len(raw) == 64, 'Live journal must contain exactly a header without records')
    values = struct.unpack('<8Q', raw)
    with (live / 'base-tags.bin').open('rb') as stream:
        tag = stream.read(80)
    require(len(tag) == 80 and tag[:8] == b'FISBTG01', 'Invalid metadata header')
    require(values[0] == int.from_bytes(b'MNGRAVL1', 'little') and values[1] == 1 and values[3] == 1_000_000_000,
            'Live header shape/version differs')
    require(values[2] == struct.unpack_from('<Q', tag, 24)[0] and values[3] == struct.unpack_from('<Q', tag, 16)[0] and
            values[4:7] == (128, 524288, 2), 'Live/metadata fingerprint or native padded shape differs')
    binding = struct.unpack('<Q', tag[72:80])[0]
    require(binding > 0 and values[-1] in (0, binding), 'Live header binding differs')
    return dict(hex=raw.hex(), sha256=hashlib.sha256(raw).hexdigest(), values=list(values),
                binding=binding, bound=values[-1] == binding, bytes=len(raw), identity=identity(live / 'live.log'))


def hist(values):
    values = sorted(map(float, values))
    require(values and all(math.isfinite(x) and x >= 0 for x in values), 'Invalid numeric samples')
    return dict(count=len(values), median=statistics.median(values), p95=values[math.ceil(.95 * len(values)) - 1], maximum=values[-1])


def score_bits(scores):
    return np.asarray(scores, dtype='<f4').tobytes().hex()


def usb_rows():
    validation = [json.loads(row) for row in (USB_MEASURE / 'queries.jsonl').read_text().splitlines()]
    require(len(validation) == 128, 'USB validation incomplete')
    selected = [json.loads(row) for row in (USB_MEASURE / 'calibration.jsonl').read_text().splitlines()]
    selected = [row for row in selected if row['nprobe'] == NPROBE]
    require(len(selected) == 64, 'USB calibration at selected budget incomplete')
    return {row['query_id']: row for row in validation[:64] + selected}


def parity(row, reference):
    require(row['query_id'] == reference['query_id'] and row['ids'] == reference['ids'] and
            score_bits(row['scores']) == score_bits(reference['scores']) and
            row['stats']['entries'] == reference['stats']['entries'] and row['stats']['bytes'] == reference['stats']['bytes'] and
            row['stats']['snapshot']['journal_bytes'] == reference['stats']['snapshot']['journal_bytes'] == 64 and
            row['stats']['snapshot']['filter_cardinality'] == reference['stats']['snapshot']['filter_cardinality'],
            'IDs, score bits, candidates or filters differ from USB/reference')


def panel():
    cases = read(USB_PROOF / 'cases.json')
    vectors = np.load(USB_PROOF / 'query-vectors.npy', allow_pickle=False)
    with np.load(USB_PROOF / 'truth.npz', allow_pickle=False) as t:
        truth, eligible = t['ids'].copy(), t['eligible'].copy()
    require(len(cases) == 128 and vectors.shape == (128, 96) and truth.shape == (128, 10) and eligible.shape == (128,), 'Panel/oracle shape differs')
    require(len({c['query_id'] for c in cases}) == 128 and [c['split'] for c in cases] == ['calibration'] * 64 + ['validation'] * 64,
            'Panel leakage or split changed')
    frozen = read(USB_PROOF / 'protocol.json')['panel']
    require([c['query_id'] for c in cases] == frozen['query_ids'] and
            hashlib.sha256(json.dumps(cases, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest() == frozen['cases_sha256'] and
            hashlib.sha256(vectors.tobytes()).hexdigest() == frozen['vectors_sha256'], 'Canonical panel changed')
    return cases, vectors, truth, eligible


def predicate_key(where):
    return json.dumps(where, sort_keys=True, separators=(',', ':'), allow_nan=False)


def filter_novelty(where, phase, seen):
    """Observed filter history only; never compile/warm a later predicate."""
    key = predicate_key(where)
    previous = seen.get(key, dict(occurrences=0, first_phase=None))
    result = dict(predicate_sha256=hashlib.sha256(key.encode()).hexdigest(),
                  prior_occurrences=previous['occurrences'],
                  first_occurrence=previous['occurrences'] == 0,
                  first_phase=previous['first_phase'] or phase,
                  seen_in_warmup=previous['first_phase'] == 'warmup')
    seen[key] = dict(occurrences=previous['occurrences'] + 1, first_phase=result['first_phase'])
    return result


def profile_summary(rows):
    return {field: hist(row['filter_profile'][field] for row in rows)
            for field in PROFILE_FIELDS if field != 'version'}


def novelty_summary(rows):
    result = {}
    for label, selected in (('first_occurrence', [r for r in rows if r['filter_novelty']['first_occurrence']]),
                            ('repeated_predicate', [r for r in rows if not r['filter_novelty']['first_occurrence']])):
        result[label] = dict(count=len(selected),
            served_ms=hist(r['served_ms'] for r in selected) if selected else None,
            filter_profile=profile_summary(selected) if selected else None,
            filter_cache=cache_summary(selected) if selected else None)
    return result


def cache_summary(rows):
    if not rows or rows[0]['filter_cache'] is None:
        require(all(r['filter_cache'] is None for r in rows), 'Mixed cache API availability')
        return None
    result = {field: hist(r['filter_cache'][field] for r in rows) for field in CACHE_FIELDS if field != 'version'}
    result['query_counts'] = dict(with_hits=sum(r['filter_cache']['hits'] > 0 for r in rows),
        with_misses=sum(r['filter_cache']['misses'] > 0 for r in rows),
        with_fallbacks=sum(r['filter_cache']['uncached_fallbacks'] > 0 for r in rows))
    result['totals'] = {field: sum(r['filter_cache'][field] for r in rows)
        for field in CACHE_FIELDS if field not in ('version', 'budget_bytes', 'owned_bytes_after')}
    return result


def validate_cache(value, profile, candidate):
    if not candidate:
        require(value is None, 'Baseline A must not report a cache')
        return
    require(isinstance(value, dict) and set(value) == set(CACHE_FIELDS), 'Cache diagnostics shape differs')
    require(all(type(v) is int and v >= 0 for v in value.values()) and value['version'] == 1, 'Invalid cache version/counter')
    require(value['budget_bytes'] == CACHE_BUDGET and value['owned_bytes_after'] <= CACHE_BUDGET, 'Cache exceeded the fixed posting-cache budget')
    require(value['payload_bytes_read'] == profile['base_payload_bytes'], 'Profile/cache file-read payload bytes disagree')


def validate_fusion(value, candidate):
    if not candidate:
        require(value is None, 'Reused baseline A must not report fusion diagnostics')
        return
    require(isinstance(value, dict) and set(value) == set(FUSION_FIELDS), 'Fusion diagnostics shape differs')
    require(all(type(v) is int and v >= 0 for v in value.values()) and value['version'] == 1,
            'Invalid fusion version/counter')
    require(value['scratch_cap_bytes'] == FUSION_SCRATCH_CAP and value['scratch_peak_bytes'] <= FUSION_SCRATCH_CAP,
            'Fusion scratch exceeded the fixed 256MiB cap')


def fusion_summary(rows):
    if not rows or rows[0].get('filter_fusion') is None:
        require(all(r.get('filter_fusion') is None for r in rows), 'Mixed fusion API availability')
        return None
    result = {field: hist(r['filter_fusion'][field] for r in rows) for field in FUSION_FIELDS if field != 'version'}
    result['query_counts'] = dict(with_fusion=sum(r['filter_fusion']['fused_groups'] > 0 for r in rows),
        with_fallbacks=sum(r['filter_fusion']['fallback_groups'] > 0 for r in rows))
    result['totals'] = {field: sum(r['filter_fusion'][field] for r in rows)
        for field in FUSION_FIELDS if field not in ('version', 'scratch_cap_bytes', 'scratch_peak_bytes')}
    return result


def validate_ordered_rank(value, candidate):
    if not candidate:
        require(value is None, 'Reused baseline A must not report ordered-rank diagnostics')
        return
    require(isinstance(value, dict) and set(value) == set(ORDERED_RANK_FIELDS), 'Ordered-rank diagnostics shape differs')
    require(all(type(v) is int and v >= 0 for v in value.values()) and value['version'] == 1,
            'Invalid ordered-rank version/counter')
    require(0 < value['shared_bytes'] <= ORDERED_RANK_MAX_SHARED_BYTES,
            'Ordered-rank shared bytes exceed the fixed cap or sidecar is absent')


def ordered_rank_summary(rows):
    if not rows or rows[0].get('ordered_rank') is None:
        require(all(r.get('ordered_rank') is None for r in rows), 'Mixed ordered-rank API availability')
        return None
    result = {field: hist(r['ordered_rank'][field] for r in rows) for field in ORDERED_RANK_FIELDS if field != 'version'}
    result['query_counts'] = dict(with_acceleration=sum(r['ordered_rank']['accelerated_groups'] > 0 for r in rows),
        with_fallbacks=sum(r['ordered_rank']['fallback_groups'] > 0 for r in rows))
    result['totals'] = {field: sum(r['ordered_rank'][field] for r in rows)
        for field in ORDERED_RANK_FIELDS if field not in ('version', 'shared_bytes', 'open_verify_ns', 'predicate_cardinality')}
    return result


def require_measured_ordered_rank(summary):
    require(summary is not None and summary['totals']['accelerated_groups'] > 0,
            'Candidate must execute ordered-rank acceleration during measured validation queries')


def validate_rank_parallel(value):
    require(isinstance(value,dict) and set(value)==set(RANK_PARALLEL_FIELDS) and
            all(type(v) is int and v>=0 for v in value.values()) and value['version']==1,
            'Invalid ordered-rank parallel diagnostics')
    require(value['configured_threads']==RANK_THREADS and value['actual_max_threads']<=RANK_THREADS,
            'Ordered-rank configured/actual thread count differs')
    if value['blocks_evaluated']:
        require(value['actual_max_threads']==RANK_THREADS, 'Nonempty ordered-rank query did not use four threads')


def rank_parallel_summary(rows):
    for row in rows: validate_rank_parallel(row['rank_parallel'])
    return dict(configured_threads=RANK_THREADS,
        queries=len(rows), queries_using_four_threads=sum(r['rank_parallel']['actual_max_threads']==RANK_THREADS for r in rows),
        blocks_evaluated=sum(r['rank_parallel']['blocks_evaluated'] for r in rows),
        actual_max_threads=hist(r['rank_parallel']['actual_max_threads'] for r in rows))


def closed_a5_reference():
    proof=A5_WORK/'preparation-a1'; folder=A5_WORK/'campaign-a1'
    contract=read(proof/'contract.json'); state=read(folder/'state.json'); audit=read(folder/'audit.json')
    require(state['status']=='complete' and state['audit_sha256']==sha(folder/'audit.json') and
            state['contract_sha256']==sha(proof/'contract.json') and audit['status']=='pass' and
            audit['new_validation_measurements']==128 and audit['passes']==state['passes'] and
            audit['cross_pass_and_usb_ids_score_bits_candidates_filters_identical'], 'A5 additional reference must be complete and audited')
    require(contract['libraries']['new']['sha256']==A5_LIBRARY_SHA and contract['context_memory_bytes']==CONTEXT_MEMORY and
            contract['filter_cache_budget_bytes']['new']==CACHE_BUDGET and contract['cpu']==5 and contract['threads']==1 and
            contract['ordered_rank']['sha256']==ORDERED_RANK_SHA, 'A5 memory/library/sidecar/CPU comparison contract differs')
    evidence=[proof/'contract.json',proof/'binding.json',folder/'state.json',folder/'audit.json']
    last_exit=0
    require([p['pass_index'] for p in state['passes']]==[1,2], 'A5 needs exactly two completed B passes')
    for p in state['passes']:
        i=p['pass_index']; run=folder/f'pass{i}-new'; terminal=read(folder/f'terminal-pass{i}.json')
        require(p['status']=='complete' and p['output']==str(run) and sha(run/'report.json')==p['report_sha256'] and
                terminal==p['terminal'] and terminal['MainPID']=='0' and terminal['SubState']=='exited' and
                terminal['Result']=='success' and terminal['ExecMainStatus']=='0' and terminal['InvocationID']==p['invocation'],
                'A5 reference pass is not successfully closed')
        require(int(terminal['ExecMainStartTimestampMonotonic'])>=last_exit, 'A5 reference passes overlap')
        last_exit=int(terminal['ExecMainExitTimestampMonotonic'])
        evidence.append(folder/f'terminal-pass{i}.json')
        evidence.extend(run/n for n in ('report.json','pass-contract.json','queries.jsonl','terminal-memory.json','opening.json',
                                       'pre-open-eviction.json','score-audit.json','served-summary.json'))
    result=dict(label='a5_one_cpu',comparison='noninterleaved_with_hardware_budget_change',campaign=str(folder),
        cpu_affinity=[5],cpu_quota_percent=100,rank_threads=1,context_threads=1,passes=state['passes'],
        library=contract['libraries']['new'],grouped=audit['grouped']['new'],last_campaign_exit_monotonic=last_exit,
        audit_sha256=sha(folder/'audit.json'),contract_sha256=sha(proof/'contract.json'),
        limitations='Closed a5 measurements reused; new a7 changes CPU affinity/quota and rank threads from one to four; not an interleaved or same-compute-budget comparison')
    return result,evidence


def closed_baseline():
    """Accept only the completed, audited a3 campaign and its saved terminal receipts."""
    previous = read(PRIOR_PREPARATION / 'contract.json')
    prior_binding = read(PRIOR_PREPARATION / 'binding.json')
    state = read(PRIOR_CAMPAIGN / 'state.json')
    audit = read(PRIOR_CAMPAIGN / 'audit.json')
    require(previous['status'] == 'prepared' and previous['order'] == list(BANK_ORDER) and
            previous['libraries']['old'] == dict(path=str(OLD_LIBRARY), sha256=OLD_SHA), 'Reused A contract differs')
    require(state['status'] == 'complete' and state['audit_sha256'] == sha(PRIOR_CAMPAIGN / 'audit.json') and
            state['contract_sha256'] == sha(PRIOR_PREPARATION / 'contract.json'), 'A3 campaign must be closed and audited first')
    require(audit['status'] == 'pass' and audit['validation_measurements'] == 256 and
            audit['cross_pass_and_usb_ids_score_bits_candidates_filters_identical'] and
            audit['passes'] == state['passes'], 'A3 qualification audit failed or differs from state')
    for path, digest in audit['proof_sha256'].items():
        require(sha(path) == digest, 'A3 audited preparation changed: ' + path)
    require(len(state['passes']) == 4, 'A3 needs all four closed passes')
    last_exit = 0
    evidence = [PRIOR_PREPARATION / 'contract.json', PRIOR_PREPARATION / 'binding.json',
                PRIOR_CAMPAIGN / 'state.json', PRIOR_CAMPAIGN / 'audit.json']
    reused = []
    for i, current in enumerate(state['passes']):
        terminal_path = PRIOR_CAMPAIGN / f'terminal-pass{i}.json'
        terminal = read(terminal_path)
        require(current['pass_index'] == i and current['variant'] == BANK_ORDER[i] and current['status'] == 'complete' and
                terminal == current['terminal'], 'A3 pass identity/status differs')
        require(terminal['MainPID'] == '0' and terminal['SubState'] == 'exited' and terminal['Result'] == 'success' and
                terminal['ExecMainStatus'] == '0' and terminal['InvocationID'] == current['invocation'], 'A3 worker not successfully closed')
        require(int(terminal['ExecMainStartTimestampMonotonic']) >= last_exit and
                int(terminal['ExecMainExitTimestampMonotonic']) > 0, 'A3 passes overlap or lack closure time')
        last_exit = int(terminal['ExecMainExitTimestampMonotonic'])
        evidence.append(terminal_path)
        if i in REUSED_A_INDICES:
            folder = PRIOR_CAMPAIGN / f'pass{i}-old'
            require(Path(current['output']) == folder and sha(folder / 'report.json') == current['report_sha256'],
                    'Reused A folder/report changed')
            reused.append(dict(current, evidence_origin='reused_closed_a3_A_pass'))
            evidence.extend(folder / name for name in ('report.json', 'pass-contract.json', 'queries.jsonl',
                'terminal-memory.json', 'pre-open-eviction.json', 'score-audit.json', 'served-summary.json'))
    reused_baseline = dict(comparison=COMPARISON, campaign=str(PRIOR_CAMPAIGN), preparation=str(PRIOR_PREPARATION),
        pass_indices=list(REUSED_A_INDICES), passes=reused, last_campaign_exit_monotonic=last_exit,
        contract_sha256=sha(PRIOR_PREPARATION / 'contract.json'), binding_sha256=sha(PRIOR_PREPARATION / 'binding.json'),
        audit_sha256=sha(PRIOR_CAMPAIGN / 'audit.json'), state_sha256=sha(PRIOR_CAMPAIGN / 'state.json'),
        limitations='A passes predate both new B passes; this is not ABBA and cannot control temporal/order effects like an interleaved comparison')
    return previous, prior_binding, reused_baseline, evidence
