#!/usr/bin/env python3
"""Restartable, bounded conversion of an immutable fbin prefix to unit FP16.

Each durable output chunk has its own source/output SHA256. A restart validates
the committed tail and truncates only bytes beyond the last durable receipt in
this converter's private output. Source identity and conversion contract cannot
change. The chunk ledger is evidence of full coverage, not a whole-file SHA.
"""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import resource
import shutil
import struct
import time

import numpy as np


def sha(data):
    return hashlib.sha256(data).hexdigest()


def syncdir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic(path, value):
    tmp = path.with_suffix(path.suffix + '.tmp')
    with tmp.open('w') as stream:
        json.dump(value, stream, indent=2, allow_nan=False)
        stream.write('\n'); stream.flush(); os.fsync(stream.fileno())
    os.replace(tmp, path); syncdir(path.parent)


def identity(path):
    st = path.stat()
    return dict(path=str(path), device=st.st_dev, inode=st.st_ino,
                size=st.st_size, mtime_ns=st.st_mtime_ns, ctime_ns=st.st_ctime_ns)


def memory():
    result = {'rss_peak_bytes': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024}
    group = next(row.split(':', 2)[2] for row in Path('/proc/self/cgroup').read_text().splitlines() if row.startswith('0:'))
    root = Path('/sys/fs/cgroup') / group.lstrip('/')
    for name in ('memory.max', 'memory.peak', 'memory.swap.max', 'memory.swap.current'):
        if (root / name).exists():
            value = (root / name).read_text().strip()
            result[name] = int(value) if value != 'max' else value
    if (root / 'memory.events').exists():
        result['memory.events'] = dict((k, int(v)) for k, v in (r.split() for r in (root / 'memory.events').read_text().splitlines()))
    return result


def convert(source, output, count=None, chunk_rows=262144, reserve_bytes=50_000_000_000):
    output = Path(output).absolute()
    output.parent.mkdir(parents=True, exist_ok=True)
    with open(str(output) + '.lock', 'a+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _convert_locked(source, output, count, chunk_rows, reserve_bytes)


def _convert_locked(source, output, count, chunk_rows, reserve_bytes):
    source, output = Path(source).resolve(), Path(output).absolute()
    if source == output or output.is_symlink():
        raise ValueError('Output must be a separate private file, never a symlink')
    if chunk_rows < 1:
        raise ValueError('chunk_rows must be positive')
    output.parent.mkdir(parents=True, exist_ok=True)
    contract_path = Path(str(output) + '.contract.json')
    ledger_path = Path(str(output) + '.chunks.jsonl')
    state_path = Path(str(output) + '.state.json')
    started = time.monotonic()
    source_id = identity(source)
    with source.open('rb', buffering=0) as src:
        header = src.read(8)
        if len(header) != 8:
            raise ValueError('Truncated source header')
        n, dim = struct.unpack('<II', header)
        count = n if count is None else count
        if not (0 < count <= n and 0 < dim <= 65536) or source_id['size'] != 8 + n * dim * 4:
            raise ValueError('Invalid source shape/size or requested count')
        contract = dict(version=1, source=source_id, source_shape=[n, dim],
                        output=str(output), output_shape=[count, dim],
                        normalization='float64 L2 normalization then nearest FP16; nonfinite/zero rows rejected',
                        chunk_rows=chunk_rows)
        if contract_path.exists():
            if json.loads(contract_path.read_text()) != contract:
                raise ValueError('Source identity or conversion contract changed')
        else:
            if output.exists() or ledger_path.exists():
                raise ValueError('Refusing to adopt an unowned output/ledger')
            atomic(contract_path, contract)
        # A receipt is committed only when its newline and output are durable.
        receipts, completed = [], 0
        if ledger_path.exists():
            raw_ledger = ledger_path.read_bytes()
            cut = raw_ledger.rfind(b'\n') + 1
            if cut != len(raw_ledger):
                backup = ledger_path.with_name(ledger_path.name + '.partial-' + str(time.time_ns()))
                backup.write_bytes(raw_ledger[cut:])
                with ledger_path.open('r+b') as ledger:
                    ledger.truncate(cut); ledger.flush(); os.fsync(ledger.fileno())
            for line in raw_ledger[:cut].splitlines():
                row = json.loads(line)
                if row['first'] != completed or row['count'] < 1 or row['count'] > chunk_rows:
                    raise ValueError('Noncontiguous or invalid receipt')
                completed += row['count']; receipts.append(row)
            if completed > count:
                raise ValueError('Ledger exceeds declared corpus')
        if completed and not output.exists():
            raise ValueError('Committed output is missing')
        mode = 'r+b' if output.exists() else 'x+b'
        with output.open(mode, buffering=0) as dst, ledger_path.open('ab', buffering=0) as ledger:
            expected_header = struct.pack('<II', count, dim)
            if dst.seek(0, 2) == 0:
                dst.write(expected_header); os.fsync(dst.fileno()); syncdir(output.parent)
            dst.seek(0)
            if dst.read(8) != expected_header:
                raise ValueError('Output header changed')
            durable_size = 8 + completed * dim * 2
            if output.stat().st_size < durable_size:
                raise ValueError('Committed output is truncated')
            if receipts:
                tail = receipts[-1]
                raw = os.pread(dst.fileno(), tail['count'] * dim * 2, 8 + tail['first'] * dim * 2)
                if sha(raw) != tail['output_sha256']:
                    raise ValueError('Committed tail digest differs; no repair attempted')
            dst.truncate(durable_size); os.fsync(dst.fileno())
            initial = completed
            src.seek(8 + completed * dim * 4); dst.seek(durable_size)
            for first in range(completed, count, chunk_rows):
                size = min(chunk_rows, count - first)
                if shutil.disk_usage(output.parent).free < reserve_bytes + size * dim * 2:
                    raise RuntimeError('Disk reserve admission failed')
                raw = src.read(size * dim * 4)
                if len(raw) != size * dim * 4:
                    raise ValueError('Source ended prematurely')
                values = np.frombuffer(raw, '<f4').reshape(size, dim).astype(np.float64)
                norm = np.sqrt(np.einsum('ij,ij->i', values, values))
                if not np.isfinite(values).all() or not np.isfinite(norm).all() or np.any(norm == 0):
                    raise ValueError(f'Invalid vector in source chunk starting at {first}')
                values /= norm[:, None]
                encoded = values.astype('<f2').tobytes()
                if dst.write(encoded) != len(encoded):
                    raise OSError('Short output write')
                os.fsync(dst.fileno())
                row = dict(first=first, count=size, source_sha256=sha(raw), output_sha256=sha(encoded))
                line = (json.dumps(row, sort_keys=True) + '\n').encode()
                if ledger.write(line) != len(line):
                    raise OSError('Short receipt write')
                os.fsync(ledger.fileno())
                completed = first + size
                for fd, offset, length in ((src.fileno(), 8 + first * dim * 4, len(raw)),
                                          (dst.fileno(), 8 + first * dim * 2, len(encoded))):
                    os.posix_fadvise(fd, offset, length, os.POSIX_FADV_DONTNEED)
                del values, norm, encoded, raw
                elapsed = time.monotonic() - started
                atomic(state_path, dict(status='running', completed=completed, total=count,
                                        resumed_at=initial, elapsed_seconds=elapsed,
                                        rows_per_second=(completed-initial)/elapsed, memory=memory()))
            if identity(source) != source_id:
                raise ValueError('Source identity changed during conversion')
            final = dict(status='complete', completed=completed, total=count, dim=dim,
                         output_size=output.stat().st_size, source_identity=source_id,
                         output_identity=identity(output), resumed_at=initial,
                         elapsed_seconds=time.monotonic()-started,
                         ledger_sha256=sha(ledger_path.read_bytes()), memory=memory())
            atomic(state_path, final)
    return final


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('source'); parser.add_argument('output')
    parser.add_argument('--count', type=int)
    parser.add_argument('--chunk-rows', type=int, default=262144)
    parser.add_argument('--reserve-bytes', type=int, default=50_000_000_000)
    args = parser.parse_args()
    print(json.dumps(convert(args.source, args.output, args.count, args.chunk_rows, args.reserve_bytes)))
