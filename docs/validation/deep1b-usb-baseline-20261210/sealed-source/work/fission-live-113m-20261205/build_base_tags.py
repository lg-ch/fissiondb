#!/usr/bin/env python3
"""Build immutable native base metadata from bounded raw-column reads.

No vector files are opened. The native overlay must already be initialized,
closed, and contain only its 64-byte journal header plus its ordered schema.
The three source columns are read-only and verified against supplied hashes.
A private counting-sort file stores four bytes per present document. Its mmap
is the only allocation proportional to document count (454 MB at 113M), and
each Roaring payload is built and serialized separately. Identical radix
prefix intervals share payloads, including long chains for sparse dates.

This is deliberately one-shot: existing output or work directories are refused;
failed attempts retain their work/proofs for diagnosis rather than overwrite.
"""
import argparse
from contextlib import ExitStack
import ctypes as C
import ctypes.util
import fcntl
import hashlib
import json
import mmap
import os
from pathlib import Path
import resource
import struct
import sys
import time
import traceback

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
from fissiondb import _anchor_ordered
from fissiondb.metatypes import encode_meta

HEADER = struct.Struct('<8s9Q')
ENTRY = struct.Struct('<256sQQQ')
LIVE = struct.Struct('<8Q')
MAGIC = b'FISBTG01'
LIVE_MAGIC = 0x314C564152474E4D
MAX_INDEX_BYTES = 64 * 1024 * 1024
MAX_PAYLOAD_BYTES = 512 * 1024 * 1024
MAX_ENTRIES = MAX_INDEX_BYTES // ENTRY.size
MAX_GROUPED_BYTES = 512 * 1024 * 1024


def identity(path):
    s = Path(path).stat()
    return dict(device=s.st_dev, inode=s.st_ino, size=s.st_size,
                mtime_ns=s.st_mtime_ns, ctime_ns=s.st_ctime_ns)


def json_new(path, value):
    with Path(path).open('x') as out:
        json.dump(value, out, sort_keys=True, indent=2)
        out.write('\n')
        out.flush()
        os.fsync(out.fileno())


def progress(work, **value):
    path = work / 'progress.tmp'
    with path.open('w') as out:
        json.dump(dict(time_ns=time.time_ns(), **value), out, sort_keys=True)
        out.write('\n')
        out.flush()
        os.fsync(out.fileno())
    os.replace(path, work / 'progress.json')


def memory():
    result = dict(maxrss_bytes=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024)
    try:
        relative = next(x[3:] for x in Path('/proc/self/cgroup').read_text().splitlines()
                        if x.startswith('0::'))
        root = Path('/sys/fs/cgroup') / relative.lstrip('/')
        for name in ('memory.max', 'memory.peak', 'memory.current', 'memory.events',
                     'memory.swap.max', 'memory.swap.current'):
            result[name] = (root / name).read_text().strip()
    except (OSError, StopIteration):
        pass
    return result


class Roaring:
    def __init__(self):
        self.lib = C.CDLL(ctypes.util.find_library('roaring') or 'libroaring.so')
        self.hashlib = C.CDLL(ctypes.util.find_library('xxhash') or 'libxxhash.so')
        specs = {
            'roaring_bitmap_create': ([], C.c_void_p),
            'roaring_bitmap_free': ([C.c_void_p], None),
            'roaring_bitmap_add_many': ([C.c_void_p, C.c_size_t, C.c_void_p], None),
            'roaring_bitmap_add_range_closed': ([C.c_void_p, C.c_uint32, C.c_uint32], None),
            'roaring_bitmap_run_optimize': ([C.c_void_p], C.c_bool),
            'roaring_bitmap_shrink_to_fit': ([C.c_void_p], C.c_size_t),
            'roaring_bitmap_get_cardinality': ([C.c_void_p], C.c_uint64),
            'roaring_bitmap_portable_size_in_bytes': ([C.c_void_p], C.c_size_t),
            'roaring_bitmap_portable_serialize': ([C.c_void_p, C.c_void_p], C.c_size_t),
            'roaring_bitmap_portable_deserialize_safe': ([C.c_void_p, C.c_size_t], C.c_void_p),
            'roaring_bitmap_to_uint32_array': ([C.c_void_p, C.c_void_p], None),
        }
        for name, (args, returns) in specs.items():
            fn = getattr(self.lib, name)
            fn.argtypes, fn.restype = args, returns
        self.hashlib.XXH64.argtypes = [C.c_void_p, C.c_size_t, C.c_uint64]
        self.hashlib.XXH64.restype = C.c_uint64

    def new(self):
        pointer = self.lib.roaring_bitmap_create()
        if not pointer:
            raise MemoryError('roaring_bitmap_create')
        return pointer

    def free(self, pointer):
        self.lib.roaring_bitmap_free(pointer)

    def add(self, pointer, ids):
        ids = np.ascontiguousarray(ids, dtype='<u4')
        if len(ids):
            self.lib.roaring_bitmap_add_many(pointer, len(ids), ids.ctypes.data)

    def xxh(self, data):
        return self.hashlib.XXH64(data, len(data), 0)

    def serialize(self, pointer):
        self.lib.roaring_bitmap_run_optimize(pointer)
        self.lib.roaring_bitmap_shrink_to_fit(pointer)
        size = self.lib.roaring_bitmap_portable_size_in_bytes(pointer)
        if not 0 < size <= MAX_PAYLOAD_BYTES:
            raise ValueError('Portable bitmap exceeds native payload limit')
        buf = C.create_string_buffer(size)
        if self.lib.roaring_bitmap_portable_serialize(pointer, buf) != size:
            raise RuntimeError('Portable serialization length mismatch')
        return buf.raw

    def deserialize_ids(self, payload):
        """Small-fixture verification only; production never expands bitmaps."""
        pointer = self.lib.roaring_bitmap_portable_deserialize_safe(payload, len(payload))
        if not pointer:
            raise ValueError('Invalid portable bitmap')
        try:
            count = self.lib.roaring_bitmap_get_cardinality(pointer)
            ids = np.empty(count, dtype='<u4')
            self.lib.roaring_bitmap_to_uint32_array(pointer, ids.ctypes.data)
            return ids
        finally:
            self.free(pointer)


def raw_blocks(stream, itemsize, count, block_rows):
    for first in range(0, count, block_rows):
        size = min(block_rows, count-first)
        raw = stream.read(size * itemsize)
        if len(raw) != size * itemsize:
            raise ValueError('Truncated raw column')
        yield first, raw


def source_read(stream, size):
    raw = stream.read(size)
    if len(raw) != size:
        raise ValueError('Truncated raw column')
    return raw


def evict_read(stream, first, size):
    # Read-only pages may be dropped immediately; no system-wide cache changes.
    os.posix_fadvise(stream.fileno(), first, size, os.POSIX_FADV_DONTNEED)


def sha256_small(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def verify_artifact(path, expected_size):
    """Hash only the newly built artifact, without filling the page cache."""
    digest = hashlib.sha256()
    size = 0
    with path.open('rb', buffering=0) as stream:
        while raw := stream.read(1024*1024):
            digest.update(raw)
            evict_read(stream, size, len(raw))
            size += len(raw)
    if size != expected_size:
        raise ValueError('New bitmap artifact size changed before publication')
    return digest.hexdigest()


def disk_admission(live_dir, work_parent, n, reserve):
    """Keep the explicit reserve on every affected filesystem.

    Conservative portable bound: at most 17 ordered memberships plus one
    category and category-presence membership per document; allow 20 bytes
    per membership, all index entries, and a separate four-byte ID spool.
    Prefix/payload sharing substantially reduces the actual output.
    """
    if not isinstance(reserve, int) or reserve < 0:
        raise ValueError('Invalid disk reserve')
    requirements = [(live_dir, n*19*20 + MAX_INDEX_BYTES + MAX_ENTRIES*8),
                    (work_parent, n*4 + 64*1024*1024)]
    by_device = {}
    for path, required in requirements:
        device = path.stat().st_dev
        vfs = os.statvfs(path)
        free = vfs.f_bavail * vfs.f_frsize
        row = by_device.setdefault(device, dict(path=str(path), free_bytes=free,
                                               required_bytes_bound=0, reserve_bytes=reserve))
        row['free_bytes'] = min(row['free_bytes'], free)
        row['required_bytes_bound'] += required
    for row in by_device.values():
        row['admitted'] = row['free_bytes'] >= row['required_bytes_bound'] + reserve
        if not row['admitted']:
            raise OSError('Disk admission failed: ' + json.dumps(row, sort_keys=True))
    return list(by_device.values())


def prefix_plan(values, field):
    """Map each exact codec tag to its contiguous interval of distinct values."""
    plan = {}
    for i, value in enumerate(values):
        for key in _anchor_ordered.encode({field: int(value)}, {field: 'timestamp'}):
            if key in plan:
                low, high = plan[key]
                if high != i:
                    raise AssertionError('Radix prefix is not a contiguous interval')
                plan[key] = (low, i+1)
            else:
                plan[key] = (i, i+1)
        if len(plan) > MAX_ENTRIES-3:
            raise ValueError('Ordered dictionary exceeds native 64MiB index limit')
    return plan


def count_sources(paths, n, block_rows, expected_hashes, max_values, rr, work):
    counts = {}
    digests = {name: hashlib.sha256() for name in paths}
    category = [rr.new(), rr.new()]
    try:
        with ExitStack() as stack:
            streams = {k: stack.enter_context(p.open('rb', buffering=0)) for k, p in paths.items()}
            for first in range(0, n, block_rows):
                size = min(block_rows, n-first)
                raw = {k: source_read(streams[k], size * width)
                       for k, width in [('category', 4), ('dates', 8), ('presence', 1)]}
                for k, data in raw.items():
                    digests[k].update(data)
                cat = np.frombuffer(raw['category'], '<u4')
                valid = np.frombuffer(raw['presence'], 'u1')
                dates = np.frombuffer(raw['dates'], '<i8')
                if np.any(cat > 1) or np.any(valid > 1):
                    raise ValueError('Expected category IDs 0/1 and presence bytes 0/1')
                for group in range(2):
                    ids = (np.flatnonzero(cat == group) + first).astype('<u4')
                    rr.add(category[group], ids)
                unique, sizes = np.unique(dates[valid != 0], return_counts=True)
                for value, count in zip(unique, sizes):
                    value = int(value)
                    counts[value] = counts.get(value, 0) + int(count)
                if len(counts) > max_values:
                    raise ValueError('Date cardinality exceeds explicit memory bound')
                for name, width in [('category', 4), ('dates', 8), ('presence', 1)]:
                    evict_read(streams[name], first*width, size*width)
                if first // block_rows % 16 == 0:
                    progress(work, stage='count', documents=first+size, distinct_dates=len(counts))
        hashes = {k: d.hexdigest() for k, d in digests.items()}
        if hashes != expected_hashes:
            raise ValueError(f'Source SHA mismatch: expected={expected_hashes}, actual={hashes}')
        return counts, category, hashes
    except BaseException:
        for pointer in category:
            rr.free(pointer)
        raise


def counting_sort(paths, n, values, counts, block_rows, work, expected_hashes):
    """Group uint32 IDs by exact int64 value; every group's IDs remain sorted."""
    offsets = np.concatenate((np.array([0], dtype='<u8'), np.cumsum(counts, dtype='<u8')))
    cursor = offsets[:-1].copy()
    target = work / 'date-group-ids.u32'
    total = int(offsets[-1])
    with target.open('x+b', buffering=0) as out:
        out.truncate(total * 4)
        if not total:
            os.fsync(out.fileno())
            return target, offsets
        with mmap.mmap(out.fileno(), total * 4, access=mmap.ACCESS_WRITE) as mm:
            grouped = np.ndarray((total,), dtype='<u4', buffer=mm)
            hashes = {k: hashlib.sha256() for k in ('dates', 'presence')}
            with paths['dates'].open('rb', buffering=0) as dates, paths['presence'].open('rb', buffering=0) as presence:
                for first in range(0, n, block_rows):
                    size = min(block_rows, n-first)
                    raw = source_read(dates, size*8)
                    valid_raw = source_read(presence, size)
                    hashes['dates'].update(raw)
                    hashes['presence'].update(valid_raw)
                    valid = np.frombuffer(valid_raw, 'u1') != 0
                    ids = np.flatnonzero(valid).astype('<u4') + np.uint32(first)
                    selected = np.frombuffer(raw, '<i8')[valid]
                    if len(selected):
                        # Stable local sort preserves ascending IDs within each date.
                        order = np.argsort(selected, kind='stable')
                        selected, ids = selected[order], ids[order]
                        group = np.searchsorted(values, selected)
                        if np.any(group >= len(values)) or np.any(values[group] != selected):
                            raise ValueError('Date source changed between counting and sorting')
                        unique, starts, sizes = np.unique(group, return_index=True, return_counts=True)
                        if np.any(cursor[unique] + sizes > offsets[unique+1]):
                            raise ValueError('Date counts changed between passes')
                        positions = np.repeat(cursor[unique] - starts.astype('<u8'), sizes) + np.arange(len(ids), dtype='<u8')
                        grouped[positions] = ids
                        cursor[unique] += sizes.astype('<u8')
                    evict_read(dates, first*8, size*8)
                    evict_read(presence, first, size)
                    if first // block_rows % 16 == 0:
                        progress(work, stage='group', documents=first+size, grouped_documents=int(cursor.sum()-offsets[:-1].sum()))
            if any(hashes[k].hexdigest() != expected_hashes[k] for k in hashes):
                raise ValueError('Source contents changed between passes')
            if not np.array_equal(cursor, offsets[1:]):
                raise AssertionError('Counting-sort did not populate every allocated ID')
            del grouped
            mm.flush()
            os.fsync(out.fileno())
        os.posix_fadvise(out.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
    return target, offsets


def write_store(path, plan, categories, category_field, category_names, n,
                fingerprint, grouped_path, offsets, rr, block_rows, work):
    groups = {}
    for key, interval in plan.items():
        groups.setdefault(interval, []).append(key)
    category_keys = [encode_meta({category_field: value}) for value in category_names]
    entries = {}
    all_keys = set(plan)
    for keys in category_keys:
        all_keys.update(keys)
    if len(all_keys) > MAX_ENTRIES:
        raise ValueError('Native index table exceeds 64MiB')
    table_bytes = len(all_keys) * ENTRY.size
    data_start = HEADER.size + table_bytes
    duplicate_payloads = {}
    unique_count = 0
    with path.open('x+b', buffering=0) as out:
        out.truncate(data_start)
        next_offset = data_start

        def append(pointer, keys, expected_count):
            nonlocal next_offset, unique_count
            if rr.lib.roaring_bitmap_get_cardinality(pointer) != expected_count:
                raise AssertionError('Bitmap cardinality differs from counted source')
            payload = rr.serialize(pointer)
            checksum = rr.xxh(payload)
            signature = (len(payload), checksum)
            reference = None
            for candidate in duplicate_payloads.get(signature, []):
                if os.pread(out.fileno(), len(payload), candidate[0]) == payload:
                    reference = candidate
                    break
            if reference is None:
                reference = (next_offset, len(payload), checksum)
                out.seek(next_offset)
                if out.write(payload) != len(payload):
                    raise OSError('Short bitmap payload write')
                next_offset += len(payload)
                unique_count += 1
                duplicate_payloads.setdefault(signature, []).append(reference)
            for key in keys:
                encoded = key.encode('utf-8')
                if not 0 < len(encoded) < 256 or any(x < 32 or x == 127 for x in encoded):
                    raise ValueError('Invalid native metadata key')
                old = entries.setdefault(encoded, reference)
                if old != reference:
                    raise ValueError('Metadata key collision')

        for group, pointer in enumerate(categories):
            keys = [x for x in category_keys[group] if x != category_field+':*']
            append(pointer, keys, rr.lib.roaring_bitmap_get_cardinality(pointer))
        all_docs = rr.new()
        try:
            if n:
                rr.lib.roaring_bitmap_add_range_closed(all_docs, 0, n-1)
            append(all_docs, [category_field+':*'], n)
        finally:
            rr.free(all_docs)
        with grouped_path.open('rb', buffering=0) as grouped:
            for ordinal, ((low, high), keys) in enumerate(sorted(groups.items())):
                pointer = rr.new()
                try:
                    first, stop = int(offsets[low]), int(offsets[high])
                    grouped.seek(first*4)
                    for start in range(first, stop, block_rows):
                        size = min(block_rows, stop-start)
                        raw = source_read(grouped, size*4)
                        rr.add(pointer, np.frombuffer(raw, '<u4'))
                        evict_read(grouped, start*4, size*4)
                    append(pointer, keys, stop-first)
                finally:
                    rr.free(pointer)
                if ordinal % 128 == 0:
                    # Bound dirty cache while retaining failed artifacts.
                    os.fdatasync(out.fileno())
                    os.posix_fadvise(out.fileno(), data_start, 0, os.POSIX_FADV_DONTNEED)
                    progress(work, stage='serialize', groups=ordinal+1, total_groups=len(groups),
                             file_bytes=next_offset, unique_payloads=unique_count)
        if len(entries) != len(all_keys):
            raise AssertionError('Missing metadata dictionary entries')
        table = b''.join(ENTRY.pack(key, *reference) for key, reference in sorted(entries.items()))
        header0 = HEADER.pack(MAGIC, 1, n, fingerprint, len(entries), len(table),
                              rr.xxh(table), next_offset-data_start, next_offset, 0)
        header_hash = rr.xxh(header0[:-8])
        if not header_hash:
            raise ValueError('Zero header checksum is reserved for unbound overlays')
        out.seek(0)
        header_bytes = header0[:-8] + struct.pack('<Q', header_hash)
        if out.write(header_bytes) != len(header_bytes) or out.write(table) != len(table):
            raise OSError('Short bitmap dictionary/header write')
        out.flush()
        os.fsync(out.fileno())
        os.posix_fadvise(out.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
    return dict(entries=len(entries), unique_payloads=unique_count, date_groups=len(groups),
                index_bytes=len(table), payload_bytes=next_offset-data_start,
                file_bytes=next_offset, header_xxh64=header_hash, index_xxh64=rr.xxh(table))


def build(*, live_dir, work_dir, category, dates, presence, expected_hashes,
          category_field='bench_group2', category_names=('g0', 'g1'),
          date_field='published_at', block_rows=262144, max_values=65536,
          disk_reserve_bytes=50_000_000_000):
    if sys.byteorder != 'little':
        raise ValueError('Native base-tags format requires a little-endian host')
    if not 256 <= block_rows <= 1048576 or not 1 <= max_values <= 65536:
        raise ValueError('Invalid explicit memory bounds')
    if set(expected_hashes) != {'category', 'dates', 'presence'} or any(
            not isinstance(v, str) or len(v) != 64 or any(c not in '0123456789abcdef' for c in v)
            for v in expected_hashes.values()):
        raise ValueError('Three source SHA256 values are required')
    if len(category_names) != 2 or len(set(category_names)) != 2 or not all(isinstance(v, str) for v in category_names):
        raise ValueError('Two distinct string category names are required')
    live_dir, work_dir = Path(live_dir).resolve(), Path(work_dir).resolve()
    paths = {k: Path(p).resolve() for k, p in [('category', category), ('dates', dates), ('presence', presence)]}
    if any(p.is_relative_to(live_dir) or p.is_relative_to(work_dir) for p in paths.values()):
        raise ValueError('Immutable input columns must be outside private output directories')
    if work_dir.is_relative_to(live_dir) or live_dir.is_relative_to(work_dir):
        raise ValueError('Build evidence and native overlay require separate directories')
    if len(set(paths.values())) != 3:
        raise ValueError('Distinct raw column files are required')
    final = live_dir / 'base-tags.bin'
    if final.exists() or final.is_symlink() or work_dir.exists():
        raise FileExistsError('Refusing to overwrite existing output or build evidence')
    if not live_dir.is_dir():
        raise ValueError('Initialize and close the private native overlay before building')
    started = time.monotonic()
    rr = Roaring()
    category_bitmaps = []
    before = {k: identity(p) for k, p in paths.items()}
    temporary = live_dir / ('.base-tags-' + str(os.getpid()) + '-' + str(time.time_ns()) + '.tmp')
    with ExitStack() as stack:
        # Match the native writer locks; never attach to an in-use overlay.
        for name in ('live.lock', 'live.log'):
            stream = stack.enter_context((live_dir / name).open('rb'))
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        journal = stream
        if os.fstat(journal.fileno()).st_size != LIVE.size:
            raise ValueError('Base tags must be attached before any live record')
        header = journal.read(LIVE.size)
        magic, version, fingerprint, n, dim, cells, copies, reserved = LIVE.unpack(header)
        if magic != LIVE_MAGIC or version not in (1, 2, 3, 4) or reserved or not 0 < n < 2**32-1:
            raise ValueError('Invalid, nonempty, or already bound native overlay header')
        if dim < 8 or cells < 1 or not 1 <= copies <= min(cells, 4):
            raise ValueError('Invalid native overlay dimensions')
        if n*4 > MAX_GROUPED_BYTES:
            raise ValueError('Corpus exceeds the explicit 512MiB counting-sort bound')
        for name, width in [('category', 4), ('dates', 8), ('presence', 1)]:
            if before[name]['size'] != n*width:
                raise ValueError('Raw column size differs from bound base document count')
        schema_path = live_dir / 'ordered-fields.json'
        if schema_path.is_symlink() or schema_path.stat().st_size > 65536:
            raise ValueError('Invalid private ordered schema file')
        schema_raw = schema_path.read_bytes()
        schema = json.loads(schema_raw)
        if schema.get('format') != 'fissiondb-anchor-ordered-v1' or schema.get('fields', {}).get(date_field) != 'timestamp':
            raise ValueError('Private overlay must declare the exact timestamp field')
        if category_field in schema['fields']:
            raise ValueError('Category field conflicts with ordered schema')
        # Validate strings with the same production codec before any output.
        _anchor_ordered.schema({date_field: 'timestamp'})
        for value in category_names:
            for key in encode_meta({category_field: value}):
                raw = key.encode('utf-8')
                if not 0 < len(raw) < 256 or any(x < 32 or x == 127 for x in raw):
                    raise ValueError('Invalid native category key')
        existing_parent = work_dir.parent
        while not existing_parent.exists():
            existing_parent = existing_parent.parent
        admission = disk_admission(live_dir, existing_parent, n, disk_reserve_bytes)
        work_dir.mkdir(parents=True, exist_ok=False)
        code_sources = [Path(__file__), ROOT / 'scripts/fissiondb/_anchor_ordered.py',
                        ROOT / 'scripts/fissiondb/_ordered_meta.py', ROOT / 'scripts/fissiondb/metatypes.py']
        code_sha256 = {str(p): sha256_small(p) for p in code_sources}
        json_new(work_dir / 'started.json', dict(status='started', sources=before,
            paths={k: str(v) for k, v in paths.items()}, expected_sha256=expected_hashes,
            live_dir=str(live_dir), live_header_sha256=hashlib.sha256(header).hexdigest(),
            base_n=n, fingerprint=fingerprint, block_rows=block_rows, max_values=max_values,
            memory_before=memory(), temporary_output=str(temporary), code_sha256=code_sha256,
            ordered_schema_sha256=hashlib.sha256(schema_raw).hexdigest(), disk_admission=admission))
        try:
            date_counts, category_bitmaps, hashes = count_sources(paths, n, block_rows,
                expected_hashes, max_values, rr, work_dir)
            values = np.array(sorted(date_counts), dtype='<i8')
            counts = np.array([date_counts[int(v)] for v in values], dtype='<u8')
            plan = prefix_plan(values, date_field)
            json_new(work_dir / 'counted.json', dict(distinct_dates=len(values),
                present_documents=int(counts.sum()), missing_documents=n-int(counts.sum()),
                category_counts=[int(rr.lib.roaring_bitmap_get_cardinality(p)) for p in category_bitmaps],
                prefix_entries=len(plan), source_sha256=hashes,
                values=[int(v) for v in values], counts=[int(c) for c in counts]))
            grouped, offsets = counting_sort(paths, n, values, counts, block_rows, work_dir, expected_hashes)
            summary = write_store(temporary, plan, category_bitmaps, category_field,
                category_names, n, fingerprint, grouped, offsets, rr, block_rows, work_dir)
            artifact_sha256 = verify_artifact(temporary, summary['file_bytes'])
            after = {k: identity(p) for k, p in paths.items()}
            if after != before:
                raise ValueError('Source file identities changed during build')
            journal.seek(0)
            if journal.read() != header or schema_path.read_bytes() != schema_raw:
                raise ValueError('Private overlay identity or schema changed during build')
            if {str(p): sha256_small(p) for p in code_sources} != code_sha256:
                raise ValueError('Builder or metadata codecs changed during construction')
            # link() atomically publishes without replacing any pre-existing file.
            os.link(temporary, final)
            directory = os.open(live_dir, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            temporary.unlink()
            result = dict(status='complete', output=str(final), output_identity=identity(final),
                base_n=n, fingerprint=fingerprint, source_sha256=hashes, sources_unchanged=True,
                sha256=artifact_sha256, code_sha256=code_sha256, code_unchanged=True,
                grouped_ids=str(grouped), grouped_bytes=grouped.stat().st_size,
                distinct_dates=len(values), present_documents=int(counts.sum()),
                category_field=category_field, category_names=list(category_names), date_field=date_field,
                seconds=time.monotonic()-started, memory_after=memory(), disk_admission=admission, **summary)
            json_new(work_dir / 'report.json', result)
            progress(work_dir, stage='complete', output=str(final), seconds=result['seconds'])
            return result
        except BaseException as exc:
            json_new(work_dir / 'failed.json', dict(status='failed', error=repr(exc),
                traceback=traceback.format_exc(), seconds=time.monotonic()-started,
                sources_after={k: identity(p) for k, p in paths.items()},
                temporary_output=str(temporary), final_output_exists=final.exists(), memory=memory()))
            raise
        finally:
            for pointer in category_bitmaps:
                rr.free(pointer)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live-dir', type=Path, required=True)
    parser.add_argument('--work-dir', type=Path, required=True)
    parser.add_argument('--fields-json', type=Path, required=True,
                        help='Existing audited fields.json with paths, dtype and SHA256')
    parser.add_argument('--category-field', default='bench_group2')
    parser.add_argument('--date-field', default='published_at')
    parser.add_argument('--block-rows', type=int, default=262144)
    parser.add_argument('--max-values', type=int, default=65536)
    args = parser.parse_args()
    manifest = json.loads(args.fields_json.read_text())
    category = manifest['columns'][args.category_field]
    dates = manifest['columns'][args.date_field]
    if category['kind'] != 'category' or category['dtype'] != '<u4' or dates['kind'] != 'timestamp' or dates['dtype'] != '<i8':
        parser.error('Unexpected audited source field types')
    names = {v: k for k, v in category['category_map'].items()}
    if set(names) != {0, 1} or len(category['category_map']) != 2:
        parser.error('Expected an exact two-category map')
    with (args.live_dir / 'live.log').open('rb') as stream:
        live = LIVE.unpack(stream.read(LIVE.size))
    if manifest['documents'] != live[3]:
        parser.error('Field manifest document count differs from private overlay')
    result = build(live_dir=args.live_dir, work_dir=args.work_dir,
        category=category['path'], dates=dates['path'], presence=dates['presence_path'],
        expected_hashes=dict(category=category['sha256'], dates=dates['sha256'], presence=dates['presence_sha256']),
        category_field=args.category_field, category_names=(names[0], names[1]), date_field=args.date_field,
        block_rows=args.block_rows, max_values=args.max_values)
    print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    main()
