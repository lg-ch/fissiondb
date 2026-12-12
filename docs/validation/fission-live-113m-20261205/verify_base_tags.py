#!/usr/bin/env python3
"""Verify native bitmap predicate sets against existing exact eligible IDs.

This opens only the private bitmap artifact and small oracle manifests/lists.
It does not open an AnchorIndex, alter its journal, or read vector data.
"""
import argparse
import ctypes as C
import hashlib
import json
import os
from pathlib import Path
import struct
import sys
import time

import numpy as np

from build_base_tags import Roaring, HEADER, ENTRY, MAX_INDEX_BYTES, MAX_PAYLOAD_BYTES
from build_base_tags import identity, json_new, memory
from fissiondb import _anchor_ordered
from fissiondb.metatypes import compile_where


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--store', required=True, type=Path)
    parser.add_argument('--cases', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    if args.output.exists():
        raise FileExistsError('Refusing to overwrite predicate verification')
    started = time.monotonic()
    rr = Roaring()
    for name in ('roaring_bitmap_or_inplace', 'roaring_bitmap_and_inplace'):
        getattr(rr.lib, name).argtypes = [C.c_void_p, C.c_void_p]
        getattr(rr.lib, name).restype = None
    cases = json.loads(args.cases.read_text())
    before = identity(args.store)
    results = []
    checked = set()
    with args.store.open('rb', buffering=0) as stream:
        raw_header = stream.read(80)
        magic, version, n, fingerprint, count, index_bytes, index_hash, payload_bytes, file_bytes, header_hash = HEADER.unpack(raw_header)
        assert magic == b'FISBTG01' and version == 1 and n == cases['documents']
        assert file_bytes == before['size'] == 80+index_bytes+payload_bytes
        assert 0 < index_bytes <= MAX_INDEX_BYTES and index_bytes == count * ENTRY.size
        assert header_hash == rr.xxh(raw_header[:72]) != 0
        table = stream.read(index_bytes)
        assert len(table) == index_bytes and rr.xxh(table) == index_hash
        entries = {}
        previous = b''
        for i in range(count):
            key, offset, size, checksum = ENTRY.unpack_from(table, i*ENTRY.size)
            key, padding = key.split(b'\0', 1)
            assert key > previous and not any(padding)
            assert not any(c < 32 or c == 127 for c in key)
            assert offset >= 80+index_bytes and 0 < size <= MAX_PAYLOAD_BYTES and offset+size <= file_bytes
            previous = key
            entries[key.decode()] = (offset, size, checksum)
        del table

        def union(keys):
            result = rr.new()
            used = set()
            try:
                for key in keys:
                    reference = entries.get(key)
                    if reference is None or reference in used:
                        continue
                    used.add(reference)
                    offset, size, checksum = reference
                    raw = os.pread(stream.fileno(), size, offset)
                    assert len(raw) == size and rr.xxh(raw) == checksum
                    pointer = rr.lib.roaring_bitmap_portable_deserialize_safe(raw, size)
                    assert pointer
                    try:
                        rr.lib.roaring_bitmap_or_inplace(result, pointer)
                    finally:
                        rr.free(pointer)
                    checked.add(reference)
                return result
            except BaseException:
                rr.free(result)
                raise

        for predicate in cases['predicates']:
            where = predicate['where']
            legacy = {key: value for key, value in where.items() if key != 'published_at'}
            flat, lengths = compile_where(legacy)
            keys, groups = _anchor_ordered.compile(where, {'published_at': 'timestamp'})
            flat, lengths = flat+keys, lengths+groups
            selected = None
            pos = 0
            try:
                for length in lengths:
                    group = union(flat[pos:pos+length])
                    pos += length
                    if selected is None:
                        selected = group
                    else:
                        try:
                            rr.lib.roaring_bitmap_and_inplace(selected, group)
                        finally:
                            rr.free(group)
                assert selected is not None and pos == len(flat)
                count = rr.lib.roaring_bitmap_get_cardinality(selected)
                assert count == predicate['eligible_count']
                ids = np.empty(count, dtype='<u4')
                rr.lib.roaring_bitmap_to_uint32_array(selected, ids.ctypes.data)
                raw = ids.tobytes()
                digest = hashlib.sha256(raw).hexdigest()
                expected_file = args.cases.parent / predicate['eligible_file']
                assert digest == predicate['eligible_ids_sha256']
                assert raw == expected_file.read_bytes()
                results.append(dict(id=predicate['id'], eligible_count=count,
                    ids_sha256=digest, matches_exact_eligible_file=True, groups=lengths))
            finally:
                if selected is not None:
                    rr.free(selected)
    after = identity(args.store)
    assert before == after
    report = dict(status='complete', base_n=n, fingerprint=fingerprint,
        store=str(args.store.resolve()), store_identity=before, store_unchanged=True,
        header_xxh64=header_hash, index_xxh64=index_hash, cases_sha256=hashlib.sha256(args.cases.read_bytes()).hexdigest(),
        predicates=results, verified_payload_count=len(checked),
        verified_payload_bytes=sum(x[1] for x in checked),
        note='Full dictionary/header verified; only predicate-referenced payloads read. No vector search or index open.',
        verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        seconds=time.monotonic()-started, memory=memory())
    json_new(args.output, report)
    print(json.dumps(report, sort_keys=True))


if __name__ == '__main__':
    main()
