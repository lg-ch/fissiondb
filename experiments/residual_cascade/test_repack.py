"""Repacking preserves paired codes and validates source checksums.

These tiny synthetic cascades exercise the disk format without opening a query
ring or ingesting vectors. They do not benchmark performance or tune recall.
"""
import collections
import ctypes as C
import hashlib
import importlib.util
from pathlib import Path
import struct

import numpy as np
import pytest

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location('cascade_repack_runner', HERE / 'run.py')
RUN = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RUN)


@pytest.fixture(scope='module')
def library(tmp_path_factory):
    path = tmp_path_factory.mktemp('cascade-repack-library') / 'cascade256.so'
    RUN.compile(path, 256)
    lib = C.CDLL(str(path))
    lib.rc_repack.argtypes = [C.c_char_p, C.c_char_p, C.c_uint32]
    lib.rc_repack.restype = C.c_int
    lib.XXH64.argtypes = [C.c_void_p, C.c_size_t, C.c_uint64]
    lib.XXH64.restype = C.c_uint64
    return path, lib


def checksum(lib, data, seed=0):
    data = bytes(data)
    buf = C.create_string_buffer(data)
    return lib.XXH64(buf, len(data), seed)


def snapshot(path):
    return {p.name: (p.stat().st_size, p.stat().st_mtime_ns,
                     hashlib.sha256(p.read_bytes()).hexdigest())
            for p in path.iterdir() if p.is_file()}


def fixture(lib, path):
    path.mkdir()
    rng = np.random.default_rng(87631)
    counts = [0, 345, 70]
    prefix, secondary, cells, hashes = bytearray(), bytearray(), [], []
    input_dim, width, suffix_width = 768, 36, 48
    for k, n in enumerate(counts):
        data = rng.integers(0, 256, size=(n, width), dtype=np.uint8).tobytes()
        tail = rng.integers(0, 256, size=(n, suffix_width), dtype=np.uint8).tobytes()
        pstart, sstart = len(prefix), len(secondary)
        cells.append((pstart, sstart, checksum(lib, data, k) if n else 0, n, 0))
        prefix.extend(data)
        prefix.extend(bytes((-len(prefix)) % 4096))
        secondary.extend(tail)
        secondary.extend(bytes((-len(secondary)) % 4096))
        for at in range(sstart, len(secondary), 4096):
            hashes.append(checksum(lib, secondary[at:at+4096], at // 4096))
    meta = struct.pack('<12Q', 0x31435341434e4f49, 256, len(counts), input_dim,
                       1024, sum(counts), 52, len(prefix), len(secondary),
                       4176 * sum(counts), 123, 456)
    meta += b''.join(struct.pack('<QQQII', *cell) for cell in cells)
    meta += rng.integers(-127, 128, size=(len(counts), input_dim), dtype=np.int8).tobytes()
    meta += np.ones(len(counts), dtype='<f4').tobytes()
    meta += struct.pack('<' + str(len(hashes)) + 'Q', *hashes)
    meta += struct.pack('<Q', checksum(lib, meta))
    (path / 'prefix.bin').write_bytes(prefix)
    (path / 'suffix.bin').write_bytes(secondary)
    (path / 'meta.bin').write_bytes(meta)
    return cells


def records(path, cell):
    p, s, _, n, _ = cell
    prefix = (path / 'prefix.bin').read_bytes()
    secondary = (path / 'suffix.bin').read_bytes()
    return [prefix[p+i*36:p+(i+1)*36] + secondary[s+i*48:s+(i+1)*48]
            for i in range(n)]


def test_repack_preserves_paired_records_extents_and_source(library, tmp_path):
    _, lib = library
    source, target, repeat = (tmp_path / name for name in ('source', 'target', 'repeat'))
    cells = fixture(lib, source)
    before = snapshot(source)
    target.mkdir(); repeat.mkdir()
    assert lib.rc_repack(bytes(source), bytes(target), 64) == 0
    assert lib.rc_repack(bytes(source), bytes(repeat), 64) == 0
    assert snapshot(source) == before
    changed = False
    for k, cell in enumerate(cells):
        original, reordered = records(source, cell), records(target, cell)
        assert collections.Counter(reordered) == collections.Counter(original)
        changed |= reordered != original
        new_cell = struct.unpack_from('<QQQII', (target / 'meta.bin').read_bytes(), 96+k*32)
        assert new_cell[:2] == cell[:2] and new_cell[3:] == cell[3:]
    assert changed
    for name in before:
        assert (source / name).stat().st_size == (target / name).stat().st_size
        assert (target / name).read_bytes() == (repeat / name).read_bytes()
    # Anchors and scales remain byte-identical; only per-cell/page hashes change.
    begin, end = 96 + len(cells)*32, 96 + len(cells)*32 + len(cells)*(768+4)
    assert (source / 'meta.bin').read_bytes()[begin:end] == (target / 'meta.bin').read_bytes()[begin:end]


def test_large_tile_is_byte_identical(library, tmp_path):
    _, lib = library
    source, target = tmp_path / 'source', tmp_path / 'target'
    fixture(lib, source); target.mkdir()
    assert lib.rc_repack(bytes(source), bytes(target), 65536) == 0
    for name in ('prefix.bin', 'suffix.bin', 'meta.bin'):
        assert (source / name).read_bytes() == (target / name).read_bytes()


@pytest.mark.parametrize('name,code', [('prefix.bin', -7), ('suffix.bin', -8), ('meta.bin', -3)])
def test_repack_rejects_corruption_without_changing_source(library, tmp_path, name, code):
    _, lib = library
    source, target = tmp_path / 'source', tmp_path / 'target'
    fixture(lib, source); target.mkdir()
    path = source / name
    data = bytearray(path.read_bytes()); data[-17] ^= 0x80; path.write_bytes(data)
    # Prefix's last bytes are alignment padding, outside the payload checksum.
    if name == 'prefix.bin':
        data = bytearray(path.read_bytes()); data[0] ^= 1; path.write_bytes(data)
    before = snapshot(source)
    assert lib.rc_repack(bytes(source), bytes(target), 64) == code
    assert snapshot(source) == before


def test_repack_refuses_overwrite_and_invalid_tile(library, tmp_path):
    _, lib = library
    source, target = tmp_path / 'source', tmp_path / 'target'
    fixture(lib, source); target.mkdir()
    existing = target / 'prefix.bin'; existing.write_bytes(b'must remain')
    assert lib.rc_repack(bytes(source), bytes(target), 64) < 0
    assert existing.read_bytes() == b'must remain'
    assert lib.rc_repack(bytes(source), bytes(target), 0) == -1
    assert lib.rc_repack(bytes(source), bytes(target), 65537) == -1
