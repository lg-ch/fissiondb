"""Full journal/source verification on a small independently generated native log."""
import fcntl
import hashlib
import importlib.util
import json
from pathlib import Path
import struct
import time

import numpy as np
import pytest
from fissiondb import AnchorIndex
from test_anchor_ordered_base import frozen
from test_fission_base_tags_delivery import write_base_tags

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('audit_ingest_journal',
    ROOT/'work/fission-live-113m-20261205/audit_ingest_journal.py')
audit = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(audit)


@pytest.fixture
def journal(frozen, tmp_path):
    source, vectors, _ = frozen
    live = tmp_path/'live'
    fields = {'published_at':'timestamp'}
    options = dict(directory=source/'index', base_path=source/'base.f16bin',
                   residual_dir=source/'residual', live_dir=live, ordered_fields=fields,
                   fission_cell_capacity=64, auto_pack_bytes=0)
    with AnchorIndex(**options):
        pass
    header = (live/'live.log').read_bytes()
    fingerprint = struct.unpack_from('<Q', header, 16)[0]
    write_base_tags(live/'base-tags.bin', {'bench_group2=g0':list(range(len(vectors)))},
                    len(vectors), fingerprint)
    n, inserted = len(vectors), 17
    categories = np.arange(n, dtype='<u4')%2
    choices = np.array([-2**63, 2**53+1, 0, 1000001, 2**63-1], dtype='<i8')
    dates = choices[np.arange(n)%len(choices)]
    validity = (np.arange(n)%4 != 0).astype('u1')
    paths = {name:tmp_path/name for name in ('category', 'dates', 'valid')}
    for key, values in (('category',categories), ('dates',dates), ('valid',validity)):
        paths[key].write_bytes(values.tobytes())
    ledger = tmp_path/'batches.jsonl'
    with AnchorIndex(**options) as index, ledger.open('w') as stream:
        for first in range(0, inserted, 4):
            end = min(first+4, inserted)
            metadata = []
            for i in range(first,end):
                value = {'bench_group2':f'g{categories[i]}'}
                if validity[i]: value['published_at'] = int(dates[i])
                metadata.append(value)
            ids = index.insert_batch(vectors[first:end], metadata,
                       idempotency_keys=[f'113m-live-{i}' for i in range(first,end)], group_commit=True)
            stream.write(json.dumps({'operation':'insert_batch','source_first':first,'count':end-first,
                'ids_first':int(ids[0]),'allocated_count':index.count,
                'journal_bytes':index.stats()['journal_bytes'],'ack_ms':0.1,
                'ack_monotonic':time.monotonic()})+'\n')
    return dict(live_dir=live, base_path=source/'base.f16bin',
                category_path=paths['category'],date_path=paths['dates'],valid_path=paths['valid'],
                ledger_path=ledger, base_n=n, dim=vectors.shape[1], inserted=inserted,
                ordered_fields=fields,batch_size=4,block_rows=3)


def test_checks_every_native_insert_and_leaves_all_sources_unchanged(journal):
    inputs = [p for p in journal['live_dir'].iterdir() if p.is_file()]
    before = {p:(p.stat().st_size,p.stat().st_mtime_ns,hashlib.sha256(p.read_bytes()).hexdigest()) for p in inputs}
    report = audit.audit_journal(**journal)
    assert report['insertions_verified'] == 17 and report['acknowledged_batches_verified'] == 5
    assert report['all_metadata_exact'] and report['all_idempotency_tokens_and_payload_digests_exact']
    assert report['normalized_vectors_bit_identical'] == 17
    assert report['journal_sha256'] == hashlib.sha256((journal['live_dir']/'live.log').read_bytes()).hexdigest()
    assert before == {p:(p.stat().st_size,p.stat().st_mtime_ns,hashlib.sha256(p.read_bytes()).hexdigest()) for p in inputs}


@pytest.mark.parametrize('fault', ['checksum', 'vector', 'tags', 'receipt', 'chain', 'extra_tail', 'ledger'])
def test_corruption_and_semantic_mismatch_fail_closed(journal, fault):
    path = journal['live_dir']/'live.log'
    data = bytearray(path.read_bytes())
    if fault == 'ledger':
        rows = [json.loads(line) for line in journal['ledger_path'].read_text().splitlines()]
        rows[0]['journal_bytes'] += 1
        journal['ledger_path'].write_text('\n'.join(map(json.dumps,rows))+'\n')
    elif fault == 'extra_tail':
        path.write_bytes(data+b'\0')
    else:
        size = struct.unpack_from('<I',data,68)[0]
        if fault == 'checksum':
            data[64+72] ^= 1
        else:
            if fault == 'vector':
                struct.pack_into('<f',data,64+80,0.5)
            elif fault == 'tags':
                data[64+size-2] ^= 1
            elif fault == 'receipt':
                data[64+80+journal['dim']*4] ^= 1
            elif fault == 'chain':
                struct.pack_into('<Q',data,64+32,77)
            data[64+72:64+80] = b'\0'*8
            struct.pack_into('<Q',data,64+72,audit.xxh64(bytes(data[64:64+size])))
        path.write_bytes(data)
    with pytest.raises(audit.InvalidJournal):
        audit.audit_journal(**journal)


def test_refuses_concurrent_native_writer_lock(journal):
    with (journal['live_dir']/'live.lock').open('rb') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            audit.audit_journal(**journal)
