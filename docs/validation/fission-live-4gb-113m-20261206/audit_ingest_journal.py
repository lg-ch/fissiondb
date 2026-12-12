"""Read-only full ingestion audit, after writer exit and before mutations.

Every authoritative kind-6 insert is checked, including rows outside the search
predicates. The only output is a new evidence JSON; no native index is opened.
"""
import argparse
from contextlib import ExitStack
import ctypes as C
import ctypes.util
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import resource
import struct
import time

import numpy as np
from fissiondb._anchor_ordered import encode, schema
from fissiondb.metatypes import encode_meta

WORK = Path(os.environ["FISSION_LIVE_4GB_RUN_DIR"]).resolve()
LIVE = struct.Struct('<8Q')
RECORD = struct.Struct('<8I4Q2IQ')
BASE_TAGS = struct.Struct('<8s9Q')
LIVE_MAGIC = 0x314C564152474E4D
RECORD_MAGIC = 0x31524c41
assert LIVE.size == 64 and RECORD.size == 80 and BASE_TAGS.size == 80


class InvalidJournal(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise InvalidJournal(message)


def xxh64(data):
    return int(_xxh64(data, len(data), 0))


_xxh_library = C.CDLL(ctypes.util.find_library('xxhash'))
_xxh64 = _xxh_library.XXH64
_xxh64.argtypes = [C.c_void_p, C.c_size_t, C.c_uint64]
_xxh64.restype = C.c_uint64


def identity(fd):
    s = os.fstat(fd)
    return dict(device=s.st_dev, inode=s.st_ino, bytes=s.st_size,
                mtime_ns=s.st_mtime_ns, ctime_ns=s.st_ctime_ns)


def read(fd, count, offset):
    value = os.pread(fd, count, offset)
    require(len(value) == count, f'Truncated read at {offset}, expected {count}')
    return value


def expected_tags(category, date, present, fields):
    require(category in (0, 1), 'Unknown source category')
    require(present in (0, 1), 'Invalid date presence byte')
    # Same pure codecs and ordering as anchors._tags; no AnchorIndex/CDLL import.
    tags = encode_meta({'bench_group2': f'g{category}'}, {})
    tags += encode({'published_at': date} if present else {}, fields)
    return list(dict.fromkeys(t.encode('utf8') for t in tags))


def request_digest(source_f32, tags, source_id):
    token = hashlib.sha256(f'113m-live-{source_id}'.encode()).digest()
    digest = hashlib.sha256(source_f32.tobytes())
    for tag in sorted(tags):
        digest.update(struct.pack('<I', len(tag)))
        digest.update(tag)
    return token, digest.digest()


def memory():
    result = {'rss_peak_bytes': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024}
    group = next(row.split(':', 2)[2] for row in Path('/proc/self/cgroup').read_text().splitlines()
                 if row.startswith('0:'))
    root = Path('/sys/fs/cgroup') / group.lstrip('/')
    for name in ('memory.max', 'memory.peak', 'memory.current', 'memory.swap.max', 'memory.swap.current'):
        value = (root/name).read_text().strip()
        result[name] = int(value) if value != 'max' else value
    result['memory.events'] = dict((key, int(value)) for key, value in
                                   (line.split() for line in (root/'memory.events').read_text().splitlines()))
    return result


def audit_journal(*, live_dir, base_path, category_path, date_path, valid_path,
                  ledger_path, base_n, dim, inserted, ordered_fields,
                  batch_size=256, block_rows=256):
    """Verify a quiescent insert-only journal with bounded buffers; never write it."""
    require(0 < inserted <= base_n and base_n + inserted < 2**32-1, 'Invalid expected counts')
    require(8 <= dim <= 1024 and 1 <= block_rows <= 256 and 1 <= batch_size <= 256, 'Invalid explicit bounds')
    fields = schema(ordered_fields)
    require(fields == {'published_at': 'timestamp'}, 'Unexpected campaign schema')
    paths = dict(lock=Path(live_dir)/'live.lock', journal=Path(live_dir)/'live.log',
                 declaration=Path(live_dir)/'ordered-fields.json', base_tags=Path(live_dir)/'base-tags.bin',
                 base=Path(base_path), category=Path(category_path), dates=Path(date_path), valid=Path(valid_path),
                 ledger=Path(ledger_path))
    started = time.monotonic()
    with ExitStack() as stack:
        descriptors = {}
        for name, path in paths.items():
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            stack.callback(os.close, fd)
            descriptors[name] = fd
            if name in ('lock', 'journal'):
                # Refuse a live writer, and pin the journal against replacement.
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        before = {name: identity(fd) for name, fd in descriptors.items()}
        require(before['declaration']['bytes'] <= 65536, 'Oversized schema')
        declaration = json.loads(read(descriptors['declaration'], before['declaration']['bytes'], 0))
        require(declaration == {'format': 'fissiondb-anchor-ordered-v1', 'fields': fields}, 'Schema mismatch')
        journal = descriptors['journal']
        header = read(journal, LIVE.size, 0)
        magic, version, fingerprint, n, width, cells, copies, binding = LIVE.unpack(header)
        require(magic == LIVE_MAGIC and 1 <= version <= 4, 'Invalid live header')
        require((n, width) == (base_n, dim), 'Live dimensions/count mismatch')
        require(1 <= copies <= 4 and copies <= cells <= 1_000_000, 'Invalid cell layout')
        bh = read(descriptors['base_tags'], BASE_TAGS.size, 0)
        bm, bv, bn, bf, count, index_bytes, index_hash, payload_bytes, file_bytes, bhash = BASE_TAGS.unpack(bh)
        require(bm == b'FISBTG01' and bv == 1 and (bn, bf) == (n, fingerprint), 'Base-tags identity mismatch')
        require(bhash != 0 and bhash == xxh64(bh[:72]) == binding, 'Base-tags journal binding mismatch')
        require(index_bytes == count*280 and file_bytes == 80+index_bytes+payload_bytes == before['base_tags']['bytes'],
                'Base-tags header lengths mismatch')
        # Base-tags payload correctness is audited separately; never reread 942MB here.
        require(struct.unpack('<II', read(descriptors['base'], 8, 0)) == (n, dim), 'Source vector header mismatch')
        require(before['base']['bytes'] == 8+n*dim*2, 'Source vector file length mismatch')
        for key, size in (('category', 4), ('dates', 8), ('valid', 1)):
            require(before[key]['bytes'] == n*size, f'Source {key} length mismatch')
        heads = np.zeros(cells, dtype='<u8')
        journal_hash = hashlib.sha256(header)
        source_hashes = {k: hashlib.sha256() for k in ('base', 'category', 'dates', 'valid')}
        actual_vectors_hash, expected_vectors_hash = hashlib.sha256(), hashlib.sha256()
        metadata_hash, requests_hash = hashlib.sha256(), hashlib.sha256()
        ledger_fd = os.dup(descriptors['ledger'])
        ledger = stack.enter_context(os.fdopen(ledger_fd, 'rb'))
        ledger_hash = hashlib.sha256()
        end = before['journal']['bytes']
        offset, batches, exact_vectors, max_error = 64, 0, 0, 0.0
        last_ack = -math.inf
        for first in range(0, inserted, block_rows):
            number = min(block_rows, inserted-first)
            blocks = {'base': read(descriptors['base'], number*dim*2, 8+first*dim*2),
                      'category': read(descriptors['category'], number*4, first*4),
                      'dates': read(descriptors['dates'], number*8, first*8),
                      'valid': read(descriptors['valid'], number, first)}
            for name, block in blocks.items():
                source_hashes[name].update(block)
            vectors = np.frombuffer(blocks['base'], '<f2').reshape(number, dim).astype('<f4')
            categories = np.frombuffer(blocks['category'], '<u4')
            dates = np.frombuffer(blocks['dates'], '<i8')
            validity = np.frombuffer(blocks['valid'], 'u1')
            for within in range(number):
                source_id = first+within
                require(offset+80 <= end, f'Missing record for source {source_id}')
                rh = read(journal, 80, offset)
                rmagic, size, kind, doc_id, *rest = RECORD.unpack(rh)
                rcells, previous, key_bytes, nkeys, checksum = rest[:4], rest[4:8], *rest[8:]
                require(rmagic == RECORD_MAGIC and kind == 6 and doc_id == n+source_id,
                        f'Unexpected kind/ID at source {source_id}')
                require(nkeys <= 256 and key_bytes <= 65536 and size == 80+dim*4+64+key_bytes,
                        f'Invalid record layout at source {source_id}')
                require(offset+size <= end, f'Torn record at source {source_id}')
                payload = read(journal, size-80, offset+80)
                journal_hash.update(rh); journal_hash.update(payload)
                require(xxh64(rh[:72]+b'\0'*8+payload) == checksum, f'Checksum mismatch at source {source_id}')
                require(len(set(rcells[:copies])) == copies and all(0 <= c < cells for c in rcells[:copies]),
                        f'Invalid routing cells at source {source_id}')
                require(all(x == 0 for x in rcells[copies:]+previous[copies:]), 'Nonzero unused routing slots')
                for c, old in zip(rcells[:copies], previous[:copies]):
                    require(int(heads[c]) == old, f'Broken previous chain at source {source_id}')
                    heads[c] = offset
                actual_bytes = payload[:dim*4]
                actual = np.frombuffer(actual_bytes, '<f4')
                source = vectors[within]
                high_precision = source.astype(np.float64)
                norm = math.sqrt(float(np.dot(high_precision, high_precision)))
                require(np.isfinite(high_precision).all() and math.isfinite(norm) and norm > 0, 'Invalid source vector')
                expected = (high_precision/norm).astype('<f4')
                # FP64 reduction grouping can change the final FP32 rounding by
                # one ULP. Two representable neighbours permit that, not a broad
                # absolute error on small coordinates. Zero coordinates stay zero.
                lower, upper = expected.copy(), expected.copy()
                for _ in range(2):
                    lower = np.nextafter(lower, np.float32(-np.inf))
                    upper = np.nextafter(upper, np.float32(np.inf))
                require(np.isfinite(actual).all() and np.all(actual >= lower) and np.all(actual <= upper),
                        f'Normalized vector mismatch at source {source_id}')
                require(np.all(actual[source == 0] == 0), 'Nonzero normalized zero coordinate')
                require(abs(float(np.dot(actual.astype(np.float64), actual.astype(np.float64)))-1) < 1e-6,
                        'Stored vector is not unit length')
                exact_vectors += int(actual_bytes == expected.tobytes())
                max_error = max(max_error, float(np.max(np.abs(actual.astype(np.float64)-expected.astype(np.float64)))))
                actual_vectors_hash.update(actual_bytes); expected_vectors_hash.update(expected.tobytes())
                tags = expected_tags(int(categories[within]), int(dates[within]), int(validity[within]), fields)
                expected_keys = b''.join(tag+b'\0' for tag in tags)
                raw_keys = payload[dim*4+64:]
                require(nkeys == len(tags) and raw_keys == expected_keys, f'Exact metadata mismatch at source {source_id}')
                token, digest = request_digest(source, tags, source_id)
                require(payload[dim*4:dim*4+64] == token+digest, f'Idempotency receipt mismatch at source {source_id}')
                metadata_hash.update(struct.pack('<II', doc_id, len(raw_keys)));metadata_hash.update(raw_keys)
                requests_hash.update(token+digest)
                offset += size
                completed = source_id+1
                if completed % batch_size == 0 or completed == inserted:
                    line = ledger.readline()
                    require(bool(line), 'Missing acknowledged batch receipt')
                    ledger_hash.update(line); receipt = json.loads(line)
                    start = batches*batch_size
                    require(receipt['operation'] == 'insert_batch' and receipt['source_first'] == start and
                            receipt['count'] == completed-start and receipt['ids_first'] == n+start and
                            receipt['allocated_count'] == n+completed and receipt['journal_bytes'] == offset,
                            f'Batch receipt mismatch at source {source_id}')
                    require(math.isfinite(receipt['ack_ms']) and receipt['ack_ms'] >= 0 and
                            math.isfinite(receipt['ack_monotonic']) and receipt['ack_monotonic'] >= last_ack,
                            'Invalid ACK timestamps')
                    last_ack = receipt['ack_monotonic'];batches += 1
        require(offset == end, 'Unexpected additional records or trailing bytes')
        require(ledger.read(1) == b'', 'Unexpected additional batch receipts')
        after = {name: identity(fd) for name, fd in descriptors.items()}
        require(before == after, 'An input changed during audit')
        return {'status': 'pass', 'scope': 'every authoritative ingestion record, not only filter-eligible rows',
                'base_n': n, 'dimensions': dim, 'insertions_verified': inserted,
                'record_kind': 6, 'all_ids_contiguous': True, 'all_checksums_exact': True,
                'all_metadata_exact': True, 'all_idempotency_tokens_and_payload_digests_exact': True,
                'routing_previous_chains_exact': True, 'acknowledged_batches_verified': batches,
                'journal_bytes': end, 'journal_sha256': journal_hash.hexdigest(),
                'ledger_sha256': ledger_hash.hexdigest(), 'header_hex': header.hex(),
                'base_tags_header_sha256': hashlib.sha256(bh).hexdigest(),
                'base_tags_binding': binding, 'normalized_vectors_bit_identical': exact_vectors,
                'normalization_tolerance_float32_ulps_per_coordinate': 2,
                'maximum_normalized_coordinate_error': max_error,
                'stored_vectors_sha256': actual_vectors_hash.hexdigest(),
                'reference_normalized_vectors_sha256': expected_vectors_hash.hexdigest(),
                'metadata_records_sha256': metadata_hash.hexdigest(), 'receipts_sha256': requests_hash.hexdigest(),
                'source_prefix_sha256': {name: value.hexdigest() for name, value in source_hashes.items()},
                'source_prefix_rows': [0, inserted], 'source_prefix_vector_hash_excludes_file_header': True,
                'sources_before_and_after': before, 'all_input_fds_read_only': True,
                'exclusive_native_writer_excluded_by_shared_directory_and_journal_locks': True,
                'block_rows': block_rows, 'head_array_bytes': int(heads.nbytes),
                'seconds': time.monotonic()-started}


def publish(path, report):
    data = (json.dumps(report, indent=2, allow_nan=False)+'\n').encode()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'wb') as out:
            out.write(data);out.flush();os.fsync(out.fileno())
    finally:
        directory = os.open(Path(path).parent, os.O_RDONLY | os.O_DIRECTORY)
        try: os.fsync(directory)
        finally: os.close(directory)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=WORK/'config.json')
    args = parser.parse_args()
    config = json.loads(args.config.read_text())
    initial = memory()
    require(isinstance(initial['memory.max'], int) and initial['memory.max'] <= config['memory_max'] == 4_000_000_000,
            'Run this audit in its own <=4GB cgroup')
    require(initial['memory.swap.max'] == initial['memory.swap.current'] == 0, 'Swap must be disabled')
    report = audit_journal(live_dir=config['live'], base_path=config['base'],
        category_path='/home/chatelet/fission-cascade-categories-113m-20261119/field-2.u32',
        date_path='/home/chatelet/fission-cascade-ranges-113m-20261122/published_at.i64',
        valid_path='/home/chatelet/fission-cascade-ranges-113m-20261122/published_at.valid8',
        ledger_path=WORK/'ingestion/batches.jsonl', base_n=config['corpus_count'], dim=config['dim'],
        inserted=config['initial_plan']['live_insertions'], ordered_fields=config['ordered_fields'])
    report['memory'] = memory()
    require(all(report['memory']['memory.events'][k] == 0 for k in ('oom', 'oom_kill', 'oom_group_kill')),
            'OOM observed during audit')
    report['auditor_sha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    publish(WORK/'ingestion/journal-audit.json', report)
    print(json.dumps(report), flush=True)


if __name__ == '__main__':
    main()
