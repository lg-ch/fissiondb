#!/usr/bin/env python3
"""Prove and prepare a private aligned text/vector subset, without reindexing.

The retained vector cells/anchors are inherited from the 113M index. This is not
a fresh small-corpus ANN build. Source text IDs are kept, and every source body
is compared to its original JSONL record before vector IDs are inferred.
"""
import argparse
import ctypes as C
import gc
import gzip
import hashlib
import json
import os
from pathlib import Path
import resource
import sqlite3
import struct
import time

os.environ.update(OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1')
import numpy as np

HERE = Path(__file__).resolve().parent
SC_MAGIC = 0x3143535441545352
MISSING = np.uint32(0xffffffff)
CELL = np.dtype([('prefix', '<u8'), ('suffix', '<u8'), ('checksum', '<u8'),
                 ('count', '<u4'), ('reserved', '<u4')])
TAIL = np.dtype([('offset', '<u8'), ('id', '<u4'), ('code', 'u1', 32), ('reserved', '<u4')])
XXH = C.CDLL('libxxhash.so.0')
XXH.XXH64.argtypes = [C.c_void_p, C.c_size_t, C.c_uint64]
XXH.XXH64.restype = C.c_uint64
XXH.XXH64_createState.restype = C.c_void_p
XXH.XXH64_reset.argtypes = [C.c_void_p, C.c_uint64]
XXH.XXH64_update.argtypes = [C.c_void_p, C.c_void_p, C.c_size_t]
XXH.XXH64_digest.argtypes = [C.c_void_p]
XXH.XXH64_digest.restype = C.c_uint64
XXH.XXH64_freeState.argtypes = [C.c_void_p]


def identity(path):
    stat = Path(path).stat()
    return dict(device=stat.st_dev, inode=stat.st_ino, size=stat.st_size, mtime_ns=stat.st_mtime_ns)


def sha256(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda: f.read(1024*1024), b''): h.update(block)
    return h.hexdigest()


def save(path, value):
    path = Path(path); temporary = path.with_suffix(path.suffix+'.tmp')
    with temporary.open('w') as f:
        json.dump(value, f, indent=2); f.write('\n'); f.flush(); os.fsync(f.fileno())
    os.replace(temporary, path)


def memory():
    result = dict(maxrss_bytes=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024)
    for line in Path('/proc/self/cgroup').read_text().splitlines():
        if line.startswith('0::'):
            group = Path('/sys/fs/cgroup') / line.split('::', 1)[1].lstrip('/')
            for name in ('memory.current', 'memory.peak', 'memory.max', 'memory.swap.max', 'memory.events'):
                result[name] = (group/name).read_text().strip()
    return result


def capped():
    state = memory()
    if not 990_000_000 <= int(state['memory.max']) <= 1_000_000_000 or state['memory.swap.max'] != '0':
        raise RuntimeError('Preparation requires a 1 GB total cgroup with zero swap')
    events = dict(line.split() for line in state['memory.events'].splitlines())
    if int(events['oom']) or int(events['oom_kill']): raise RuntimeError('Preparation observed OOM')
    return state


def progress(output, phase, **details):
    value = dict(phase=phase, wall_time=time.time(), resources=memory(), **details)
    save(output/'progress.json', value)
    print(json.dumps(dict(phase=phase, **details)), flush=True)


def sync_drop(fd):
    os.fdatasync(fd); os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)


def write_all(stream, data):
    remaining = memoryview(data)
    while remaining:
        written = stream.write(remaining)
        if written is None or written <= 0: raise OSError('Short output write')
        remaining = remaining[written:]


def backup_database(source, destination):
    """Same bounded SQLite backup protocol as tests/text_bench_support.py."""
    source = Path(source).resolve(); destination = Path(destination)
    if destination.exists(): raise FileExistsError(destination)
    src = sqlite3.connect(source.as_uri()+'?mode=ro', uri=True)
    dst = sqlite3.connect(destination)
    fd = os.open(destination, os.O_WRONLY)
    try:
        for connection in (src, dst):
            connection.execute('PRAGMA cache_size=-1024')
            connection.execute('PRAGMA mmap_size=0')
        page_size = src.execute('PRAGMA page_size').fetchone()[0]
        written = 0
        def notify(status, remaining, total):
            nonlocal written
            copied = (total-remaining)*page_size
            if copied-written >= 16*1024**2 or remaining == 0:
                sync_drop(fd); written = copied
        src.backup(dst, pages=128, progress=notify)
    finally:
        os.close(fd); dst.close(); src.close()


def published_offsets(query_path, expected_n):
    references, queries = {}, 0
    with gzip.open(query_path, 'rt') as f:
        for line in f:
            row = json.loads(line); queries += 1
            ids, offsets = row['top1k_passage_ids'], row['top1k_offsets']
            if len(ids) != len(offsets): raise ValueError('Malformed published query references')
            for docid, offset in zip(ids, offsets):
                if not isinstance(offset, int) or not 0 <= offset < expected_n:
                    raise ValueError('Published vector offset outside source')
                previous = references.setdefault(docid, offset)
                if previous != offset: raise ValueError('Conflicting published passage offsets')
    return references, queries


def align_bodies(database, shards, cursor, references, output, expected_n, min_matches=3):
    """Replay actual stored shard order: milestone batches were sometimes short."""
    n = int(cursor['count']); shard_names = {p.name: i for i, p in enumerate(shards)}
    counts = np.zeros(len(shards), dtype='<u4')
    local_rows = np.empty(n, '<u4'); local_shards = np.empty(n, 'u1')
    starts = [None]*len(shards); match_counts = [0]*len(shards); proofs = [[] for _ in shards]
    streams = [gzip.open(p, 'rb') for p in shards]
    connection = sqlite3.connect(Path(database).resolve().as_uri()+'?mode=ro', uri=True)
    connection.execute('PRAGMA cache_size=-8192'); connection.execute('PRAGMA mmap_size=0')
    consumed, utf8_bytes, previous_shard, run_length, max_run = 0, 0, None, 0, 0
    body_hash = hashlib.sha256()
    try:
        docs = connection.execute("SELECT d.id,d.body,(SELECT m.key FROM metadata AS m "
            "WHERE m.doc_id=d.id AND m.key>='source_shard=' AND m.key<'source_shard>' LIMIT 1) "
            "FROM documents AS d ORDER BY d.id")
        with gzip.open(output/'docids.jsonl.gz', 'wt', compresslevel=1) as ids:
            for local_id, body, shard_key in docs:
                if local_id != consumed or consumed >= n: raise ValueError('Text IDs are not the recorded contiguous prefix')
                if not shard_key or not shard_key.startswith('source_shard='): raise ValueError('Missing source shard metadata')
                shard = shard_names[shard_key.removeprefix('source_shard=')]
                if previous_shard != shard:
                    if previous_shard is not None and shard != (previous_shard+1) % len(shards):
                        raise ValueError('Source shard order differs from original round robin')
                    max_run = max(max_run, run_length); run_length = 0; previous_shard = shard
                run_length += 1
                if run_length > 256: raise ValueError('Unexpected oversized ingestion batch')
                line = streams[shard].readline(2*1024*1024+1)
                if not line or len(line) > 2*1024*1024: raise ValueError('Missing or oversized original passage')
                row = json.loads(line)
                if body != row['segment']: raise ValueError(f'Body mismatch at text ID {local_id}')
                encoded = body.encode('utf-8'); utf8_bytes += len(encoded)
                body_hash.update(struct.pack('<II', local_id, len(encoded))); body_hash.update(encoded)
                within = int(counts[shard]); docid = row['docid']
                if not docid.startswith(f'msmarco_v2.1_doc_{shard:02d}_'):
                    raise ValueError('Original passage ID belongs to another shard')
                if docid in references:
                    offset = references[docid]; start = offset-within
                    if starts[shard] is None: starts[shard] = start
                    if starts[shard] != start: raise ValueError('Published offsets contradict contiguous shard order')
                    match_counts[shard] += 1
                    if len(proofs[shard]) < 8:
                        proofs[shard].append(dict(local_id=local_id, docid=docid, shard_row=within, global_id=offset))
                local_rows[local_id] = within; local_shards[local_id] = shard; counts[shard] += 1
                ids.write(json.dumps(dict(id=local_id, docid=docid, shard=shard, shard_row=within))+'\n')
                consumed += 1
                if consumed % 50_000 == 0: progress(output, 'align_bodies', rows=consumed, matched_shards=sum(s is not None for s in starts))
        if consumed != n or utf8_bytes != cursor['utf8_bytes']:
            raise ValueError('Replayed corpus differs from original final cursor')
        if [f.tell() for f in streams] != cursor['offsets']:
            raise ValueError('Replayed gzip offsets differ from original cursor')
        if any(cursor['ended']) or cursor['shard'] != (previous_shard+1) % len(shards):
            raise ValueError('Unsupported or inconsistent final shard cursor')
        if any(s is None or c < min_matches for s, c in zip(starts, match_counts)):
            raise RuntimeError('Insufficient published offset proofs per shard: '+repr(match_counts))
        if starts[0] != 0 or any(a >= b for a, b in zip(starts, starts[1:])):
            raise ValueError('Inferred shard starts are not ordered from zero')
        for i, start in enumerate(starts):
            end = starts[i+1] if i+1 < len(starts) else expected_n
            if start < 0 or start+int(counts[i]) > end: raise ValueError('Inferred shard prefixes overlap')
        mapping = np.asarray(starts, '<u4')[local_shards]+local_rows
        if len(np.unique(mapping)) != n: raise ValueError('Two text IDs map to the same vector')
        mapping.tofile(output/'local_to_global.u32')
        save(output/'alignment.json', dict(documents=n, bodies_compared=n, body_sequence_sha256=body_hash.hexdigest(),
            utf8_bytes=utf8_bytes, shard_prefix_rows=counts.tolist(), shard_starts=starts,
            published_matches=match_counts, proof_examples=proofs, max_batch_rows=max(max_run, run_length),
            cursor_exact=True, mapping_sha256=sha256(output/'local_to_global.u32'),
            notes=['Actual per-document source_shard order is replayed; milestone batches can be shorter than 256.',
                   'All body strings, IDs and final gzip offsets match the private SQLite snapshot.',
                   'Global shard starts are inferred only from multiple consistent published offset/docid pairs.']))
        return mapping, proofs
    finally:
        connection.close()
        for f in streams: f.close()


def verify_published_vectors(base_path, query_path, proofs):
    chosen = {r['docid']: r['global_id'] for shard in proofs for r in shard[:3]}
    verified, errors = {}, []
    fd = os.open(base_path, os.O_RDONLY)
    try:
        with gzip.open(query_path, 'rt') as f:
            for line in f:
                row = json.loads(line)
                relevant = [(i, d) for i, d in enumerate(row['top1k_passage_ids']) if d in chosen and d not in verified]
                if not relevant: continue
                q = np.asarray(row['emb'], 'f8'); q /= np.linalg.norm(q)
                for i, docid in relevant:
                    offset = chosen[docid]
                    if row['top1k_offsets'][i] != offset: raise ValueError('Offset proof changed')
                    vector = np.frombuffer(os.pread(fd, 2048, 8+offset*2048), '<f2').astype('f8')
                    if len(vector) != 1024: raise ValueError('Truncated vector proof')
                    cosine = float(q @ vector / np.linalg.norm(vector)); published = row['top1k_cossim'][i]
                    error = abs(cosine-published); errors.append(error)
                    if not np.isfinite(error) or error > .0003: raise ValueError('Published/vector cosine disagrees')
                    verified[docid] = dict(global_id=offset, query_id=row['_id'], cosine=cosine, published=published, error=error)
                if len(verified) == len(chosen): break
        if len(verified) != len(chosen): raise ValueError('Unverified sampled vector proofs')
        return dict(samples=len(verified), tolerance=.0003, max_error=max(errors), examples=verified)
    finally: os.close(fd)


def extract_vectors(base_path, mapping, destination, output):
    fd = os.open(base_path, os.O_RDONLY); digest = hashlib.sha256(); n = len(mapping)
    try:
        with Path(destination).open('xb', buffering=0) as f:
            header = struct.pack('<II', n, 1024); write_all(f, header); digest.update(header)
            first, dirty, groups = 0, 0, 0
            while first < n:
                end = first+1
                while end < n and end-first < 4096 and int(mapping[end]) == int(mapping[end-1])+1: end += 1
                data = os.pread(fd, (end-first)*2048, 8+int(mapping[first])*2048)
                if len(data) != (end-first)*2048: raise ValueError('Truncated source vector rows')
                write_all(f, data); digest.update(data); dirty += len(data); groups += 1; first = end
                if dirty >= 16*1024**2: sync_drop(f.fileno()); dirty = 0
                if groups % 256 == 0: progress(output, 'extract_vectors', rows=first, reads=groups)
            sync_drop(f.fileno())
        return dict(rows=n, bytes=8+n*2048, contiguous_reads=groups, sha256=digest.hexdigest())
    finally: os.close(fd)


def xxhash(data, seed=0):
    return int(XXH.XXH64(data, len(data), seed))


def aligned(n): return (n+4095) & ~4095


def file_hash64(path, length):
    state = XXH.XXH64_createState()
    if not state or XXH.XXH64_reset(state, 0): raise MemoryError('XXH64 state')
    try:
        with Path(path).open('rb') as f:
            while length:
                data = f.read(min(length, 1024*1024))
                if not data: raise ValueError('Truncated checksum input')
                if XXH.XXH64_update(state, data, len(data)): raise RuntimeError('XXH64 update')
                length -= len(data)
        return int(XXH.XXH64_digest(state))
    finally: XXH.XXH64_freeState(state)


def subset_cascade(source, mapping, base, destination, output):
    """Preserve cell/assignment order and every residual byte; remap IDs only."""
    source, destination = Path(source), Path(destination); destination.mkdir(exist_ok=False)
    with (source/'meta.bin').open('rb') as f: header = list(struct.unpack('<12Q', f.read(96)))
    magic, bits, cells_n, dimension, padded, source_n, seed, old_prefix_size, old_suffix_size, *_ = header
    if magic != SC_MAGIC or bits != 256 or dimension != 1024 or padded != 1024:
        raise ValueError('This preparation supports only the frozen static 256/512 cascade')
    meta_size = 96+cells_n*(32+1024+4)+old_suffix_size//4096*8+8
    if (source/'meta.bin').stat().st_size != meta_size: raise ValueError('Malformed cascade metadata size')
    with (source/'meta.bin').open('rb') as f:
        f.seek(-8, 2); expected_meta_hash = struct.unpack('<Q', f.read(8))[0]
    if file_hash64(source/'meta.bin', meta_size-8) != expected_meta_hash: raise ValueError('Cascade metadata checksum failed')
    if (source/'prefix.bin').stat().st_size != old_prefix_size or (source/'suffix.bin').stat().st_size != old_suffix_size:
        raise ValueError('Source cascade payload size mismatch')
    cells = np.memmap(source/'meta.bin', mode='r', dtype=CELL, offset=96, shape=(cells_n,))
    suffix_hashes = np.memmap(source/'meta.bin', mode='r', dtype='<u8', offset=96+cells_n*(32+1024+4), shape=(old_suffix_size//4096,))
    reverse = np.full(source_n, MISSING, '<u4'); reverse[mapping] = np.arange(len(mapping), dtype='<u4')
    seen = np.zeros(len(mapping), dtype='u1'); new_cells = np.zeros(cells_n, dtype=CELL)
    new_hashes, prefix_offset, suffix_offset, source_assignments, kept, dirty = [], 0, 0, 0, 0, 0
    pf, sf = os.open(source/'prefix.bin', os.O_RDONLY), os.open(source/'suffix.bin', os.O_RDONLY)
    try:
        with (destination/'prefix.bin').open('xb', buffering=0) as po, (destination/'suffix.bin').open('xb', buffering=0) as so:
            for k, cell in enumerate(cells):
                count = int(cell['count']); pn, tn = aligned(count*36), aligned(count*48)
                new_cells[k]['prefix'], new_cells[k]['suffix'] = prefix_offset, suffix_offset
                if not count: continue
                if count*36 > 8*1024**2 or int(cell['prefix']) % 4096 or int(cell['suffix']) % 4096:
                    raise ValueError('Malformed source cell')
                p = os.pread(pf, pn, int(cell['prefix'])); t = os.pread(sf, tn, int(cell['suffix']))
                if len(p) != pn or len(t) != tn: raise ValueError('Truncated source cell')
                if xxhash(p[:count*36], k) != int(cell['checksum']): raise ValueError('Source prefix checksum failed')
                for j in range(0, tn, 4096):
                    page = (int(cell['suffix'])+j)//4096
                    if xxhash(t[j:j+4096], page) != int(suffix_hashes[page]): raise ValueError('Source suffix checksum failed')
                tails = np.frombuffer(t, dtype=TAIL, count=count)
                if np.any(tails['id'] >= source_n) or np.any(tails['offset'] != 8+tails['id'].astype('<u8')*2048) or np.any(tails['reserved']):
                    raise ValueError('Malformed source assignment IDs/offsets')
                ids = reverse[tails['id']]; mask = ids != MISSING; size = int(np.count_nonzero(mask))
                source_assignments += count
                if size:
                    local = ids[mask]
                    np.add.at(seen, local, 1)
                    prefixes = np.frombuffer(p, dtype='V36', count=count)[mask].tobytes()
                    selected = tails[mask].copy(); selected['id'] = local; selected['offset'] = 8+local.astype('<u8')*2048
                    secondary = selected.tobytes(); pp, tt = aligned(len(prefixes)), aligned(len(secondary))
                    prefix_payload = prefixes+bytes(pp-len(prefixes)); suffix_payload = secondary+bytes(tt-len(secondary))
                    new_cells[k]['count'] = size; new_cells[k]['checksum'] = xxhash(prefixes, k)
                    for j in range(0, tt, 4096): new_hashes.append(xxhash(suffix_payload[j:j+4096], (suffix_offset+j)//4096))
                    write_all(po, prefix_payload); write_all(so, suffix_payload); prefix_offset += pp; suffix_offset += tt; kept += size; dirty += pp+tt
                if dirty >= 16*1024**2:
                    sync_drop(po.fileno()); sync_drop(so.fileno()); dirty = 0
                if k % 2048 == 0: progress(output, 'subset_cascade', cells=k, total_cells=cells_n, kept_assignments=kept)
            sync_drop(po.fileno()); sync_drop(so.fileno())
        if not np.all((seen >= 1) & (seen <= 2)): raise ValueError('Subset has missing or duplicated source memberships')
        stats = Path(base).stat(); header[5] = len(mapping); header[7:9] = [prefix_offset, suffix_offset]
        header[9:12] = [stats.st_size, stats.st_dev, stats.st_ino]
        with (destination/'meta.bin').open('xb', buffering=0) as f, (source/'meta.bin').open('rb') as old:
            write_all(f, struct.pack('<12Q', *header)); write_all(f, new_cells.tobytes())
            old.seek(96+cells_n*32); remaining = cells_n*(1024+4)
            while remaining:
                data = old.read(min(remaining, 1024*1024))
                if not data: raise ValueError('Truncated source anchors/scales')
                write_all(f, data); remaining -= len(data)
                if remaining % (16*1024**2) < 1024*1024: sync_drop(f.fileno())
            write_all(f, np.asarray(new_hashes, '<u8').tobytes()); sync_drop(f.fileno())
        checksum = file_hash64(destination/'meta.bin', (destination/'meta.bin').stat().st_size)
        with (destination/'meta.bin').open('ab', buffering=0) as f: write_all(f, struct.pack('<Q', checksum)); sync_drop(f.fileno())
        return dict(source_documents=source_n, documents=len(mapping), source_cells=cells_n, cells=cells_n,
            source_assignments=source_assignments, assignments=kept, represented_documents=int(np.count_nonzero(seen)),
            single_assignment_documents=int(np.count_nonzero(seen == 1)), prefix_bytes=prefix_offset, suffix_bytes=suffix_offset,
            seed=seed, anchors_preserved=True, residual_bits_preserved=True, assignment_order_preserved=True,
            native_metadata_sha256=sha256(destination/'meta.bin'),
            note='200k-cell topology inherited from full corpus; not a fresh 1M build or a universal 1M latency reference.')
    finally:
        os.close(pf); os.close(sf)
        del reverse, cells, suffix_hashes
        gc.collect()


def validate_open(library, data, base):
    lib = C.CDLL(str(Path(library).resolve()))
    lib.sc_open.argtypes = [C.c_char_p, C.c_char_p]; lib.sc_open.restype = C.c_void_p
    lib.sc_close.argtypes = [C.c_void_p]; lib.sc_close.restype = None
    handle = lib.sc_open(os.fsencode(data), os.fsencode(base))
    if not handle: raise RuntimeError('Prepared subset fails native sc_open validation')
    lib.sc_close(handle)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--text-study', type=Path, default=Path('/home/chatelet/fission-text-real-msmarco-20261025'))
    parser.add_argument('--cascade', type=Path, default=Path('/home/chatelet/fission-cascade113m-20261117/cascade256'))
    parser.add_argument('--base', type=Path, default=Path('/root/mangrove-datasets/msmarco-e78737fe/base.f16bin'))
    parser.add_argument('--library', type=Path, required=True)
    args = parser.parse_args(); args.output.mkdir(parents=True, exist_ok=False)
    started = time.perf_counter()
    try:
        capped()
        manifest = json.loads((args.text_study/'manifest.json').read_text())
        cursor = json.loads((args.text_study/'cursor.json').read_text())
        if cursor['count'] != 1_000_000: raise ValueError('Expected the completed one-million text study')
        shards = [Path(r['path']) for r in manifest['shards']]; queries = Path(manifest['queries'])
        for entry, path in zip(manifest['shards'], shards):
            if any(identity(path)[k] != entry[k] for k in ('size', 'mtime_ns')): raise ValueError('Source shard changed since text ingestion')
        paths = [*shards, queries, args.base, args.library, args.text_study/'text.db',
            args.text_study/'text.db-wal', args.text_study/'cursor.json', args.text_study/'manifest.json',
            *[args.cascade/name for name in ('meta.bin', 'prefix.bin', 'suffix.bin')]]
        before = {str(p): identity(p) for p in paths if p.exists()}
        save(args.output/'plan.json', dict(source=before, configuration={k:str(v) for k,v in vars(args).items()},
            source_code_sha256=sha256(__file__), memory_max=1_000_000_000, swap_max=0,
            note='Read-only originals; fresh SQLite backup, exact ID/body replay and inherited cascade subset.'))
        with args.base.open('rb') as f: source_n, dimension = struct.unpack('<II', f.read(8))
        if dimension != 1024 or args.base.stat().st_size != 8+source_n*2048: raise ValueError('Invalid vector base')
        progress(args.output, 'backup_text')
        backup_database(args.text_study/'text.db', args.output/'text.db')
        with sqlite3.connect((args.output/'text.db').resolve().as_uri()+'?mode=ro', uri=True) as connection:
            text_generation = int(connection.execute("SELECT value FROM config WHERE key='generation'").fetchone()[0])
        progress(args.output, 'published_offsets')
        references, query_count = published_offsets(queries, source_n)
        progress(args.output, 'align_bodies', references=len(references), queries=query_count)
        mapping, proofs = align_bodies(args.output/'text.db', shards, cursor, references, args.output, source_n)
        del references; gc.collect()
        progress(args.output, 'verify_vector_proofs')
        save(args.output/'vector-proofs.json', verify_published_vectors(args.base, queries, proofs))
        base = args.output/'base.f16bin'
        vector_report = extract_vectors(args.base, mapping, base, args.output)
        save(args.output/'vectors.json', vector_report)
        progress(args.output, 'subset_cascade', rows=len(mapping))
        cascade_report = subset_cascade(args.cascade, mapping, base, args.output/'cascade256-subset', args.output)
        save(args.output/'cascade.json', cascade_report)
        progress(args.output, 'native_validation')
        validate_open(args.library, args.output/'cascade256-subset', base)
        after = {p: identity(p) for p in before}
        if before != after: raise RuntimeError('An original input changed during preparation')
        resources = capped()
        alignment = json.loads((args.output/'alignment.json').read_text())
        save(args.output/'report.json', dict(complete=True, source_unchanged=True, source=before,
            documents=len(mapping), text_generation=text_generation, verified_alignment=True,
            sourcebodyproof=alignment['body_sequence_sha256'], mapping_sha256=alignment['mapping_sha256'],
            output_identities={str(p):identity(p) for p in (args.output/'text.db', base, args.output/'cascade256-subset/meta.bin')},
            seconds=time.perf_counter()-started, vectors=vector_report, cascade=cascade_report,
            native_open_verified=True, resources=resources,
            artifact_sha256={p.name:sha256(p) for p in args.output.iterdir() if p.suffix in ('.json','.u32') and p.name not in ('report.json','progress.json')},
            note='Preparation only. No ANN recall, RRF relevance or latency result is claimed.'))
        progress(args.output, 'complete', seconds=time.perf_counter()-started)
    except BaseException as error:
        save(args.output/'failure.json', dict(error=repr(error), seconds=time.perf_counter()-started, resources=memory()))
        progress(args.output, 'failed', error=repr(error))
        raise


if __name__ == '__main__': main()
