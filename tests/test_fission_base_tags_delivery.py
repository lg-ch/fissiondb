"""Private frozen metadata plus live CRUD, snapshots, HTTP and crash recovery.

Small generated fixtures only. The portable bitmap fixture writer is independent
of the production 113M builder; it deliberately aliases identical postings.
"""
import ctypes as C
import ctypes.util
import hashlib
import http.client
import json
import os
from pathlib import Path
import signal
import struct
import subprocess
import sys
import threading

import numpy as np
import pytest

from fissiondb import AnchorIndex
from fissiondb.anchors import _tags
from fissiondb.backup import create as backup, restore
from serve_anchors import AnchorServer
from test_anchor_residual import residual

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = {'published_at': 'timestamp'}
START = 2**53


def _xxh64(value):
    library = C.CDLL(ctypes.util.find_library('xxhash'))
    library.XXH64.argtypes = [C.c_void_p, C.c_size_t, C.c_uint64]
    library.XXH64.restype = C.c_uint64
    return int(library.XXH64(value, len(value), 0))


def _portable(ids):
    library = C.CDLL(ctypes.util.find_library('roaring'))
    library.roaring_bitmap_of_ptr.argtypes = [C.c_size_t, C.POINTER(C.c_uint32)]
    library.roaring_bitmap_of_ptr.restype = C.c_void_p
    library.roaring_bitmap_portable_size_in_bytes.argtypes = [C.c_void_p]
    library.roaring_bitmap_portable_size_in_bytes.restype = C.c_size_t
    library.roaring_bitmap_portable_serialize.argtypes = [C.c_void_p, C.c_void_p]
    library.roaring_bitmap_portable_serialize.restype = C.c_size_t
    library.roaring_bitmap_free.argtypes = [C.c_void_p]
    array = (C.c_uint32 * len(ids))(*ids)
    bitmap = library.roaring_bitmap_of_ptr(len(ids), array)
    assert bitmap
    try:
        length = library.roaring_bitmap_portable_size_in_bytes(bitmap)
        output = C.create_string_buffer(length)
        assert library.roaring_bitmap_portable_serialize(bitmap, output) == length
        return output.raw
    finally:
        library.roaring_bitmap_free(bitmap)


def write_base_tags(path, postings, count, fingerprint):
    entries, payloads, seen = [], bytearray(), {}
    payload_start = 80 + len(postings)*280
    for key, ids in sorted(postings.items()):
        key = key if isinstance(key, bytes) else key.encode()
        assert 0 < len(key) < 256 and b'\x00' not in key
        values = tuple(sorted(set(ids)))
        if values not in seen:
            bitmap = _portable(values)
            seen[values] = (payload_start + len(payloads), len(bitmap), _xxh64(bitmap))
            payloads.extend(bitmap)
        entries.append(struct.pack('<256sQQQ', key, *seen[values]))
    index = b''.join(entries)
    header = struct.pack('<8s8Q', b'FISBTG01', 1, count, fingerprint, len(entries),
                         len(index), _xxh64(index), len(payloads), payload_start+len(payloads))
    path.write_bytes(header + struct.pack('<Q', _xxh64(header)) + index + payloads)
    path.chmod(0o444)


@pytest.fixture
def frozen_metadata(residual, tmp_path):
    directory, base, residual_dir, vectors = residual
    live_dir = tmp_path/'live'
    kwargs = dict(directory=directory, base_path=base, residual_dir=residual_dir,
                  live_dir=live_dir, auto_pack_bytes=0)
    with AnchorIndex(**kwargs, ordered_fields=SCHEMA) as index:
        assert index.count == len(vectors)
    header = (live_dir/'live.log').read_bytes()
    assert len(header) == 64
    fingerprint = struct.unpack_from('<Q', header, 16)[0]
    postings = {}
    for doc_id in range(len(vectors)):
        metadata = {'category': 'a' if doc_id%2 == 0 else 'b', 'published_at': START+doc_id%4}
        for key in _tags(metadata, {}, SCHEMA):
            postings.setdefault(key, []).append(doc_id)
    write_base_tags(live_dir/'base-tags.bin', postings, len(vectors), fingerprint)
    return kwargs, vectors


def selected(query, vector, ids, where):
    return set(map(int, query.search(vector, allowed_ids=ids, where=where)[0]))


def assert_current(index, vectors, added):
    with index.context(nprobe=32, rerank=5120) as query:
        assert selected(query, vectors[0], [0], {'category':'a'}) == set()
        assert selected(query, vectors[0], [0], {'published_at':{'exists':True}}) == set()
        assert selected(query, vectors[0], [0], {'category':'replacement'}) == {0}
        # add_metadata is a union; it does not mask unrelated frozen fields.
        assert selected(query, vectors[1], [1], {'category':'b', 'mark':'plus',
                                               'published_at':START+1}) == {1}
        assert selected(query, -vectors[2], [2], {'category':'moved',
                                                'published_at':START+20}) == {2}
        assert selected(query, vectors[2], [2], {'category':'a'}) == set()
        ids, scores, _ = query.search(-vectors[2], allowed_ids=[2])
        assert list(ids) == [2] and abs(float(scores[0])-1) < 3e-6
        assert selected(query, vectors[3], [3], {}) == set()
        assert selected(query, vectors[0], [added], {'category':'live',
                                                    'published_at':START-1}) == {added}
    with pytest.raises(ValueError):
        index.get_vector(3)
    rows = {r['id']:r['metadata'] for r in index.documents(start_id=0, limit=4)['rows']}
    assert rows[0] == {'category':'replacement'}
    assert rows[1]['published_at'] == START+1 and rows[1]['category'] == 'b'
    assert rows[2] == {'category':'moved', 'published_at':START+20}
    assert 3 not in rows


def mutate(index, vectors):
    index.set_metadata(0, {})
    index.add_metadata([0], {'category':'replacement'})
    index.add_metadata([1], {'mark':'plus'})
    index.update(2, -vectors[2], {'category':'moved', 'published_at':START+20})
    index.delete(3)
    index.delete(3)
    with pytest.raises(OSError):
        index.update(3, vectors[3], {'category':'resurrect'})
    added = index.insert(vectors[0], {'category':'live', 'published_at':START-1},
                         idempotency_key='persistent-live')
    assert added == len(vectors)
    return added


def test_base_and_live_metadata_replacement_survive_compaction_reopen(frozen_metadata):
    kwargs, vectors = frozen_metadata
    source = kwargs['live_dir']/'base-tags.bin'
    before = hashlib.sha256(source.read_bytes()).digest()
    with AnchorIndex(**kwargs) as index:
        with index.context(nprobe=32, rerank=5120) as query:
            assert selected(query, vectors[0], [0,1,2,3],
                            {'category':'a', 'published_at':{'gte':START, 'lt':START+1}}) == {0}
        added = mutate(index, vectors)
        assert_current(index, vectors, added)
        index.compact()
        assert_current(index, vectors, added)
    with AnchorIndex(**kwargs) as index:
        assert index.count == len(vectors)+1 and index.deleted_count == 1
        assert_current(index, vectors, added)
    assert hashlib.sha256(source.read_bytes()).digest() == before


def test_backup_inventory_restore_and_original_base_are_independent(frozen_metadata, tmp_path):
    kwargs, vectors = frozen_metadata
    saved, restored = tmp_path/'backup', tmp_path/'restored'
    with AnchorIndex(**kwargs) as index:
        added = mutate(index, vectors)
        backup(index, saved)
    manifest = json.loads((saved/'backup.json').read_text())
    assert manifest['base_tags'] is True
    metadata = manifest['files']['live/base-tags.bin']
    assert metadata['sha256'] == hashlib.sha256((saved/'live/base-tags.bin').read_bytes()).hexdigest()
    assert (saved/'live/base-tags.bin').stat().st_ino != (kwargs['live_dir']/'base-tags.bin').stat().st_ino
    with AnchorIndex(**restore(saved, restored), auto_pack_bytes=0) as index:
        assert_current(index, vectors, added)
        assert index.insert(vectors[0], {'category':'live', 'published_at':START-1},
                            idempotency_key='persistent-live') == added
        index.compact()
        assert_current(index, vectors, added)
    del manifest['files']['live/base-tags.bin']
    (saved/'backup.json').write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match='inventory'):
        restore(saved, tmp_path/'missing-inventory')
    assert not (tmp_path/'missing-inventory').exists()


def test_missing_or_changed_bound_base_tags_cannot_silently_open(frozen_metadata):
    kwargs, vectors = frozen_metadata
    with AnchorIndex(**kwargs) as index:
        index.set_metadata(0, {'category':'new'})
    source = kwargs['live_dir']/'base-tags.bin'
    saved = source.with_suffix('.saved')
    source.rename(saved)
    with pytest.raises(OSError):
        AnchorIndex(**kwargs)
    source.write_bytes(saved.read_bytes())
    # Header's fingerprint/checksum binding must not accept another index.
    content = bytearray(source.read_bytes())
    content[24] ^= 1
    content[72:80] = struct.pack('<Q', _xxh64(bytes(content[:72])))
    source.write_bytes(content)
    with pytest.raises(OSError):
        AnchorIndex(**kwargs)
    source.unlink()
    saved.rename(source)
    with AnchorIndex(**kwargs) as index:
        with index.context(nprobe=32, rerank=5120) as query:
            assert selected(query, vectors[0], [0], {'category':'new'}) == {0}


def test_acknowledged_base_and_live_changes_recover_after_sigkill(frozen_metadata, tmp_path):
    kwargs, vectors = frozen_metadata
    ack = tmp_path/'ack.json'
    code = '''
import json, os, signal, sys
from pathlib import Path
from fissiondb import AnchorIndex
config, ack = json.loads(sys.argv[1]), Path(sys.argv[2])
index = AnchorIndex(**config)
q = index.get_vector(2)
index.set_metadata(0, {})
index.add_metadata([0], {'category':'replacement'})
index.add_metadata([1], {'mark':'plus'})
index.update(2, -q, {'category':'moved', 'published_at':2**53+20})
index.delete(3)
added = index.insert(index.get_vector(4), {'category':'live', 'published_at':2**53-1}, idempotency_key='crash-live')
index.update(added, -q, {'category':'live', 'published_at':2**53-1})
dead = index.insert(q, {'category':'dead'}, idempotency_key='crash-dead')
index.delete(dead)
with ack.open('x') as out:
    json.dump({'added':added,'deleted':dead}, out); out.flush(); os.fsync(out.fileno())
os.kill(os.getpid(), signal.SIGKILL)
'''
    config = {k:str(v) if isinstance(v, Path) else v for k,v in kwargs.items()}
    result = subprocess.run([sys.executable, '-c', code, json.dumps(config), str(ack)],
        env={**os.environ, 'PYTHONPATH':str(ROOT/'scripts'), 'OMP_NUM_THREADS':'1',
             'OPENBLAS_NUM_THREADS':'1'}, capture_output=True, timeout=30)
    assert result.returncode == -signal.SIGKILL, result.stderr.decode()
    receipt = json.loads(ack.read_text())
    assert receipt == {'added':len(vectors), 'deleted':len(vectors)+1}
    with AnchorIndex(**kwargs) as index:
        assert index.count == len(vectors)+2 and index.deleted_count == 2
        assert_current(index, vectors, receipt['added'])
        with index.context(nprobe=32, rerank=5120) as query:
            assert selected(query, vectors[2], [receipt['deleted']], {}) == set()
        index.delete(receipt['deleted'])
        with pytest.raises(OSError):
            index.update(receipt['deleted'], vectors[0], {})
        index.compact()
    with AnchorIndex(**kwargs) as index:
        assert_current(index, vectors, receipt['added'])


def test_http_frozen_and_live_crud_use_identical_filter_contract(frozen_metadata):
    kwargs, vectors = frozen_metadata
    with AnchorIndex(**kwargs) as index:
        server = AnchorServer(('127.0.0.1', 0), index, workers=2, nprobe=32, rerank=5120)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        def request(path, data):
            connection = http.client.HTTPConnection(*server.server_address, timeout=5)
            connection.request('POST', path, json.dumps(data), {'Content-Type':'application/json'})
            response = connection.getresponse()
            result = response.status, json.loads(response.read())
            connection.close()
            return result
        try:
            q = vectors[0].tolist()
            def search(doc_id, where):
                status, result = request('/search', {'qvec':q, 'allowed_ids':[doc_id], 'where':where})
                assert status == 200
                return result['ids']
            assert search(0, {'category':'a', 'published_at':START}) == [0]
            assert request('/metadata', {'doc_id':0, 'metadata':{}})[0] == 200
            assert search(0, {'category':'a'}) == []
            metadata = {'category':'http', 'published_at':START+1}
            assert request('/update', {'doc_id':0, 'vec':q, 'metadata':metadata})[0] == 200
            assert search(0, {'category':'http', 'published_at':{'gt':START, 'lte':START+1}}) == [0]
            status, body = request('/insert', {'vec':q, 'metadata':metadata, 'idempotency_key':'http-live'})
            assert status == 200
            live = body['doc_id']
            for doc_id in (0, live):
                assert request('/delete', {'doc_id':doc_id})[0] == 200
                assert request('/delete', {'doc_id':doc_id})[0] == 200
                assert search(doc_id, {'category':'http'}) == []
            # Retrying the original insert receipt must not resurrect its ID.
            assert request('/insert', {'vec':q, 'metadata':metadata,
                                      'idempotency_key':'http-live'}) == (200, body)
            assert search(live, {'category':'http'}) == []
        finally:
            server.shutdown()
            thread.join(timeout=10)
            server.server_close()
        assert not thread.is_alive()
