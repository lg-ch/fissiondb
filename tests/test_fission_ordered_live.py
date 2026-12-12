"""Exact ordered metadata through durable adaptive-vector mutations.

Small exhaustive fixtures exercise the native live engine, not the lexical
engine. They establish contracts, not large-corpus latency or memory claims.
"""
import concurrent.futures
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import subprocess
import sys
import threading

import numpy as np
import pytest

from fissiondb import AnchorIndex
from fissiondb.backup import create as backup, restore


ROOT = Path(__file__).resolve().parents[1]
SCHEMA = {'date': 'timestamp', 'count': 'int64', 'price': 'float64'}
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
START = 1_767_225_600_000_000


def reopen(directory, **kwargs):
    return AnchorIndex(directory, directory / 'base.f16bin',
                       residual_dir=directory / 'residual',
                       live_dir=directory / 'live', auto_pack_bytes=0, **kwargs)


def vectors(count, seed=601):
    return np.random.default_rng(seed).normal(size=(count, 64)).astype(np.float32)


def timestamp(value):
    """Independent exact reference conversion, never through float seconds."""
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace('Z', '+00:00'))
    delta = value.astimezone(timezone.utc) - EPOCH
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def matches(metadata, where):
    for field, condition in where.items():
        value = metadata.get(field)
        present = value is not None
        if not isinstance(condition, dict):
            if not present or (value not in condition if isinstance(condition, list)
                               else value != condition):
                return False
            continue
        if not present:
            return False
        value = timestamp(value) if field == 'date' else value
        for op, bound in condition.items():
            if op == 'exists':
                assert bound is True
                continue
            if op == 'in':
                bounds = [timestamp(v) for v in bound] if field == 'date' else bound
                if value not in bounds:
                    return False
                continue
            bound = timestamp(bound) if field == 'date' else bound
            if not {'eq': value == bound, 'gt': value > bound,
                    'gte': value >= bound, 'lt': value < bound,
                    'lte': value <= bound}[op]:
                return False
    return True


def assert_exact(query, vector, data, metadata, where, deleted=()):
    eligible = [i for i, row in enumerate(metadata)
                if i not in deleted and matches(row, where)]
    ids, scores, _ = query.search(vector, where=where, top_k=10)
    if not eligible:
        assert len(ids) == len(scores) == 0
        return
    selected = np.asarray(eligible, dtype=np.int64)
    rows = np.asarray(data, dtype=np.float64)[selected]
    q = np.asarray(vector, dtype=np.float64)
    exact = (rows @ q) / (np.linalg.norm(rows, axis=1) * np.linalg.norm(q))
    order = np.lexsort((selected, -exact))[:10]
    np.testing.assert_array_equal(ids, selected[order])
    np.testing.assert_allclose(scores, exact[order], atol=2e-6, rtol=0)


def metadata_rows(count):
    integers = [-(2**63), -(2**53)-1, -1, 0, 1, 2**53, 2**53+1, 2**63-1]
    prices = [-float.fromhex('0x1.fffffffffffffp+1023'), -1.0,
              -float.fromhex('0x0.0000000000001p-1022'), -0.0, 0.0,
              float.fromhex('0x0.0000000000001p-1022'),
              np.nextafter(1.0, 2.0).item(),
              float.fromhex('0x1.fffffffffffffp+1023')]
    result = []
    for i in range(count):
        row = {'category': 'news' if i % 3 else 'sport',
               'count': integers[i % len(integers)],
               'price': prices[i % len(prices)]}
        if i % 11:
            row['date'] = START + i
        elif i % 22:
            row['date'] = None
        result.append(row)
    return result


def test_exact_ordered_predicates_before_and_after_reopen(tmp_path):
    root = tmp_path / 'db'
    data = vectors(256)
    metadata = metadata_rows(len(data))
    # Equal instants with different offsets, microseconds and pre-epoch values.
    metadata[1]['date'] = '1970-01-01T00:00:00.000001Z'
    metadata[2]['date'] = datetime(1970, 1, 1, 1, 0, 0, 1,
                                  tzinfo=timezone(timedelta(hours=1)))
    metadata[3]['date'] = '1969-12-31T23:59:59.999999Z'
    metadata[4]['date'] = 2**53 + 1
    metadata[5]['date'] = 2**53 + 2
    metadata[6]['date'] = -(2**63)
    metadata[7]['date'] = 2**63 - 1
    predicates = [
        {'category': ['news', 'sport'], 'date': {'gt': START + 40, 'lt': START + 90}},
        {'category': 'news', 'date': {'gte': START + 40, 'lte': START + 90}},
        {'date': {'eq': '1970-01-01T02:00:00.000001+02:00'}},
        {'date': {'lt': 0}},
        {'date': {'gt': 2**53, 'lt': 2**53 + 2}},
        {'date': {'in': [-1, 1, 2**63-1]}},
        {'date': {'gt': 2**63-1}},
        {'date': {'lt': -(2**63)}},
        {'date': {'gte': START + 90, 'lte': START + 40}},
        {'date': {}},
        {'date': {'exists': True}},
        {'count': {'in': [-(2**63), 2**53+1, 2**63-1]}},
        {'count': {'gt': 2**53, 'lt': 2**63-1}},
        {'count': {'eq': 2**53+1}, 'price': {'gt': 1.0}},
        {'count': {'in': []}},
        {'price': {'gt': 0.0, 'lt': 1.0}},
        {'price': {'eq': -0.0}},
        {'price': {'in': [np.nextafter(1.0, 2.0).item(), -1.0]}},
        {'price': {'lte': -float.fromhex('0x1.fffffffffffffp+1023')}},
    ]
    with AnchorIndex.create(root, 64, cell_capacity=64, auto_pack_bytes=0,
                            ordered_fields=SCHEMA) as index:
        for start in range(0, len(data), 64):
            index.insert_batch(data[start:start+64], metadata[start:start+64],
                               group_commit=True)
        index.flush_fission()
        assert index.fission_stats['splits'] > 0
        with index.context(nprobe=1536, rerank=1024) as query:
            for where in predicates:
                assert_exact(query, data[57], data, metadata, where)
        index.pack_live()
    # Omission must restore the persisted field types, not legacy integer tags.
    with reopen(root) as index:
        with index.context(nprobe=1536, rerank=1024) as query:
            for where in predicates:
                assert_exact(query, data[57], data, metadata, where)


def test_replacements_deletes_and_multiple_split_cycles_remain_exact(tmp_path):
    root = tmp_path / 'db'
    data = vectors(384, 602)
    metadata = metadata_rows(len(data))
    deleted = {2, 70, 180}
    where = {'category': 'news', 'date': {'gte': START + 40, 'lt': START + 260}}
    with AnchorIndex.create(root, 64, cell_capacity=64, auto_pack_bytes=0,
                            ordered_fields=SCHEMA) as index:
        for start in range(0, len(data), 64):
            index.insert_batch(data[start:start+64], metadata[start:start+64],
                               group_commit=True)
            index.flush_fission()
        with index.context(nprobe=1536, rerank=1024) as query:
            assert_exact(query, data[140], data, metadata, where)
            for doc_id, target in [(1, START+80), (140, START-1), (250, START+90)]:
                data[doc_id] = vectors(1, 900+doc_id)[0]
                metadata[doc_id] = {'category': 'news', 'date': target,
                                    'count': -(2**63), 'price': -0.0}
                index.update(doc_id, data[doc_id], metadata[doc_id])
            # set_metadata replaces every field and must remove old ordered tags.
            metadata[80] = {'category': 'sport', 'date': START+100}
            index.set_metadata(80, metadata[80])
            metadata[90] = {'category': 'news', 'date': None}
            index.set_metadata(90, metadata[90])
            for doc_id in deleted:
                index.delete(doc_id)
            for action in (lambda: None, index.pack_live, index.compact):
                action()
                for condition in (where, {'date': {}}, {'count': {'eq': -(2**63)}},
                                  {'category': 'sport', 'date': {'eq': START+100}}):
                    assert_exact(query, data[140], data, metadata, condition, deleted)
        assert index.fission_stats['splits'] > 1
    with reopen(root) as index:
        with index.context(nprobe=1536, rerank=1024) as query:
            assert_exact(query, data[140], data, metadata, where, deleted)


def test_filtered_searches_during_ingestion_and_splits(tmp_path):
    root = tmp_path / 'db'
    data = vectors(768, 603)
    metadata = [{'category': 'news' if i % 2 else 'sport', 'date': START+i}
                for i in range(len(data))]
    where = {'category': 'news', 'date': {'gt': START+31, 'lt': START+700}}
    begin = threading.Barrier(3)
    with AnchorIndex.create(root, 64, cell_capacity=64, auto_pack_bytes=0,
                            ordered_fields={'date': 'timestamp'}) as index:
        index.insert_batch(data[:128], metadata[:128], group_commit=True)
        contexts = [index.context(nprobe=1536, rerank=2048) for _ in range(2)]

        def reader(query):
            begin.wait(timeout=10)
            for n in range(24):
                vector = data[37+n]
                ids, scores, _ = query.search(vector, where=where)
                assert len(ids) == len(set(ids)) == 10
                assert all(matches(metadata[int(i)], where) for i in ids)
                actual = data[ids].astype(np.float64)
                q = vector.astype(np.float64)
                exact = (actual @ q) / (np.linalg.norm(actual, axis=1) * np.linalg.norm(q))
                np.testing.assert_allclose(scores, exact, atol=2e-6, rtol=0)

        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            tasks = [pool.submit(reader, query) for query in contexts]
            begin.wait(timeout=10)
            for start in range(128, len(data), 32):
                index.insert_batch(data[start:start+32], metadata[start:start+32],
                                   group_commit=True)
            for task in tasks:
                task.result(timeout=30)
        index.flush_fission()
        assert index.fission_stats['splits'] > 1
        for query in contexts:
            assert_exact(query, data[37], data, metadata, where)
            query.close()


def test_ordered_intersection_reaches_native_candidate_filter(tmp_path):
    # More than 4096 eligible IDs avoids validating only the sparse exact shortcut.
    root = tmp_path / 'db'
    data = vectors(6200, 607)
    metadata = [{'category': 'news' if i < 5000 else 'sport', 'date': START+i}
                for i in range(len(data))]
    where = {'category': 'news', 'date': {'gte': START, 'lt': START+6000}}
    with AnchorIndex.create(root, 64, cell_capacity=512, auto_pack_bytes=0,
                            ordered_fields={'date': 'timestamp'}) as index:
        for start in range(0, len(data), 256):
            index.insert_batch(data[start:start+256], metadata[start:start+256],
                               group_commit=True)
        index.flush_fission()
        with index.context(nprobe=1536, rerank=6200) as query:
            assert_exact(query, data[6100], data, metadata, where)
            assert query.search(data[6100], where=where)[2]['entries'] > 4096
            metadata[6100] = {'category': 'news', 'date': START+100}
            index.update(6100, data[6100], metadata[6100])
            assert_exact(query, data[6100], data, metadata, where)
            assert query.search(data[6100], where=where)[0][0] == 6100


def test_acknowledged_ordered_tail_recovers_after_process_death(tmp_path):
    root = tmp_path / 'db'
    code = '''
import os, sys
from pathlib import Path
import numpy as np
from fissiondb import AnchorIndex
root = Path(sys.argv[1])
x = np.random.default_rng(604).normal(size=(192, 64)).astype(np.float32)
index = AnchorIndex.create(root, 64, cell_capacity=64, auto_pack_bytes=0,
                           ordered_fields={'date': 'timestamp'})
for start in (0, 64, 128):
    rows = [{'category': 'news', 'date': 2**53+i} for i in range(start, start+64)]
    ids = index.insert_batch(x[start:start+64], rows, group_commit=True)
    assert ids[-1] == start+63
    if start == 64: index.pack_live()
index.update(1, x[191], {'category': 'news', 'date': -1})
index.delete(2)
os._exit(0)
'''
    env = {**os.environ, 'PYTHONPATH': str(ROOT/'scripts'),
           'OPENBLAS_NUM_THREADS': '1', 'OMP_NUM_THREADS': '1'}
    subprocess.run([sys.executable, '-c', code, str(root)], env=env,
                   check=True, timeout=30)
    data = vectors(192, 604)
    metadata = [{'category': 'news', 'date': 2**53+i} for i in range(len(data))]
    data[1] = data[191]
    metadata[1] = {'category': 'news', 'date': -1}
    with reopen(root) as index:
        assert index.count == 192 and index.deleted_count == 1
        index.flush_fission()
        with index.context(nprobe=1536, rerank=1024) as query:
            for where in ({'category': 'news', 'date': {'gt': 2**53+128}},
                          {'date': {'eq': -1}}, {'date': {'eq': 2**53+2}}):
                assert_exact(query, data[170], data, metadata, where, {2})


def test_schema_reload_conflict_and_rejection_on_populated_legacy(tmp_path):
    root = tmp_path / 'ordered'
    x = vectors(1, 605)[0]
    with AnchorIndex.create(root, 64, ordered_fields={'date': 'timestamp'},
                            auto_pack_bytes=0) as index:
        index.insert(x, {'category': 'news', 'date': -1})
    for fields in ({}, {'date': 'int64'}, {'date': 'timestamp', 'n': 'int64'}):
        with pytest.raises(ValueError):
            reopen(root, ordered_fields=fields)
    with reopen(root, ordered_fields={'date': 'timestamp'}) as index:
        with index.context() as query:
            assert list(query.search(x, where={'date': {'eq': -1}})[0]) == [0]

    legacy = tmp_path / 'legacy'
    with AnchorIndex.create(legacy, 64, auto_pack_bytes=0) as index:
        index.insert(x, {'category': 'news', 'date': 20261205})
    with pytest.raises(ValueError):
        reopen(legacy, ordered_fields={'date': 'timestamp'})
    with reopen(legacy) as index:
        with index.context() as query:
            assert list(query.search(x, where={'date': ('range', 20261204, 20261206)})[0]) == [0]


def test_backup_restores_ordered_schema_and_values(tmp_path):
    root = tmp_path / 'db'
    data = vectors(128, 606)
    metadata = metadata_rows(len(data))
    with AnchorIndex.create(root, 64, cell_capacity=64, auto_pack_bytes=0,
                            ordered_fields=SCHEMA) as index:
        index.insert_batch(data, metadata, group_commit=True)
        index.flush_fission()
        backup(index, tmp_path/'backup')
    kwargs = restore(tmp_path/'backup', tmp_path/'restored')
    with AnchorIndex(**kwargs) as index:
        with index.context(nprobe=1536, rerank=1024) as query:
            assert_exact(query, data[90], data, metadata,
                         {'category': 'news', 'date': {'gt': START+20, 'lt': START+100}})
            assert_exact(query, data[90], data, metadata, {'count': {'eq': 2**53+1}})
