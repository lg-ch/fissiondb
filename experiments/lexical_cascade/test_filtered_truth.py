"""Independent filtered truth: exact masks, score metric, global FTS statistics."""
import hashlib
import json
from pathlib import Path
import sqlite3
import struct
import sys

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import filtered_truth as F


def columns():
    return {
        'group': dict(values=np.array([0, 1, 0, 1, 0xffffffff], '<u4'),
            present=np.array([1, 1, 0, 1, 1], 'u1'), kind='category',
            metadata=dict(kind='category', category_map={'a': 0, 'b': 1})),
        'date': dict(values=np.array([-1, 0, 1, 2, 3], '<i8'),
            present=np.array([1, 0, 1, 1, 1], 'u1'), kind='timestamp',
            metadata=dict(kind='timestamp'))}


@pytest.mark.parametrize('where,expected', [({}, [0, 1, 2, 3, 4]),
    ({'group': 'a'}, [0]), ({'group': {'in': ['a', 'b']}}, [0, 1, 3]),
    ({'group': {'exists': True}}, [0, 1, 3]), ({'group': 'unknown'}, []),
    ({'date': {'gte': 0, 'lt': 3}}, [2, 3]), ({'date': {'gt': 1, 'lte': 3}}, [3, 4]),
    ({'date': {'range': [-1, 1]}}, [0, 2]), ({'date': {}}, [0, 2, 3, 4]),
    ({'date': {'gte': 4, 'lt': 2}}, []), ({'group': 'b', 'date': {'lt': 3}}, [3])])
def test_independent_masks(where, expected):
    np.testing.assert_array_equal(np.flatnonzero(F.oracle_mask(where, columns())), expected)
    np.testing.assert_array_equal(F.oracle_mask(where, columns(), [4, 0, 3]),
                                  [i in expected for i in [4, 0, 3]])


def test_timestamp_and_invalid_predicates():
    assert F.timestamp('1969-12-31T23:59:59.999999Z') == -1
    assert F.timestamp('1970-01-01T01:00:00+01:00') == 0
    for value in ('1970-01-01T00:00:00', '1970-01-01T00:00:00.0000001Z', True, 1.25, 2**63):
        with pytest.raises(ValueError):
            F.timestamp(value)
    for where in ({'missing': 1}, {'group': {'gt': 'a'}}, {'date': {'range': [1]}}, {'date': {'gt': True}}):
        with pytest.raises(ValueError):
            F.oracle_mask(where, columns())
    with pytest.raises(ValueError):
        F.oracle_mask({}, columns(), [5])


def fixtures(tmp_path, n=143):
    # Unequal norms ensure a cosine-renormalization regression changes the IDs.
    x = np.stack([np.arange(n, dtype='f4')/16, np.ones(n, 'f4')], axis=1).astype('<f2')
    base = tmp_path/'base.bin'
    base.write_bytes(struct.pack('<II', *x.shape)+x.tobytes())
    values = np.arange(n, dtype='<u4') % 3
    present = np.ones(n, 'u1')
    fields = {'group': dict(kind='category', category_map={'a': 0, 'b': 1, 'c': 2})}
    for name, value in [('group.u32', values), ('group.present.u8', present)]:
        (tmp_path/name).write_bytes(value.tobytes())
    fields['group'].update(path=str(tmp_path/'group.u32'), presence_path=str(tmp_path/'group.present.u8'),
        sha256=F.digest(tmp_path/'group.u32'), presence_sha256=F.digest(tmp_path/'group.present.u8'))
    predicates = [{}, {'group': 'b'}, {'group': 'missing'}]
    masks = [np.ones(n, bool), values == 1, np.zeros(n, bool)]
    cases = []
    for ci, (where, mask) in enumerate(zip(predicates, masks)):
        eligible = np.flatnonzero(mask).astype('<u4')
        cases.append(dict(id=str(ci), queries=[dict(query_id=str(qi), where=where,
            eligible_count=len(eligible), eligible_ids_sha256=hashlib.sha256(eligible.tobytes()).hexdigest()) for qi in range(2)]))
    return base, fields, cases, x, masks


def test_exhaustive_matches_bruteforce_nonunit_vectors_short_empty_ties_and_blocks(tmp_path):
    base, fields, cases, x, masks = fixtures(tmp_path)
    query = np.array([[2, 1], [0, 2]], '<f4')
    result = []
    for block in (7, 61, 500):
        ids, scores, counts, report = F.exhaustive(base, query, fields, cases, backend='cpu', block_rows=block)
        assert report['score_calls'] == (len(x)+block-1)//block
        assert report['max_error_vs_float64'] == 0
        for ci, mask in enumerate(masks):
            eligible = np.flatnonzero(mask)
            for qi, q in enumerate(query.astype('f8')):
                expected_scores = x.astype('f8') @ (q/np.linalg.norm(q))
                ordered = sorted(eligible, key=lambda i: (-expected_scores[i], i))[:100]
                np.testing.assert_array_equal(ids[ci, qi, :len(ordered)], ordered)
                np.testing.assert_allclose(scores[ci, qi, :len(ordered)], expected_scores[ordered], atol=1e-14)
                assert np.all(ids[ci, qi, len(ordered):] == F.MISSING)
                assert np.all(np.isneginf(scores[ci, qi, len(ordered):]))
                assert counts[ci, qi] == len(eligible)
        result.append((ids, scores))
    for output in result[1:]:
        np.testing.assert_array_equal(result[0][0], output[0])
        np.testing.assert_allclose(result[0][1], output[1], atol=1e-14)


def test_exhaustive_refuses_wrong_mask_proof_or_presence(tmp_path):
    base, fields, cases, _, _ = fixtures(tmp_path)
    cases[0]['queries'][0]['eligible_count'] += 1
    with pytest.raises(RuntimeError, match='eligible set'):
        F.exhaustive(base, [[1, 0], [0, 1]], fields, cases, backend='cpu')
    valid = Path(fields['group']['presence_path'])
    valid.write_bytes(bytes([2])+valid.read_bytes()[1:])
    with pytest.raises(ValueError, match='Presence'):
        F.exhaustive(base, [[1, 0], [0, 1]], fields, cases, backend='cpu')


def make_fts(path):
    c = sqlite3.connect(path)
    c.execute('CREATE TABLE config(key TEXT PRIMARY KEY,value TEXT)')
    c.execute("INSERT INTO config VALUES('generation','3912')")
    c.execute("CREATE VIRTUAL TABLE postings USING fts5(body,tokenize='unicode61 remove_diacritics 2')")
    docs = ['apple apple pear', 'apple pear pear pear', 'pear', 'orange orange orange', 'apple orange']
    c.executemany('INSERT INTO postings(rowid,body) VALUES (?,?)', enumerate(docs))
    c.commit()
    c.close()
    return docs


def test_raw_filtered_fts_keeps_global_statistics_and_filters_before_limit(tmp_path):
    path = tmp_path/'text.db'
    docs = make_fts(path)
    before = F.identity(path), F.digest(path)
    oracle = F.RawFilteredFTS(path, columns(), 3912)
    try:
        global_rank = oracle.search('apple pear', None, 5)
        assert global_rank['status'] == 'ok'
        where = {'group': 'b'}
        eligible = np.array([1, 3], '<u4')
        digest = hashlib.sha256(eligible.tobytes()).hexdigest()
        table = oracle.table(where, len(eligible), digest)
        assert table == oracle.table(where, len(eligible), digest)
        plan = oracle.connection.execute('EXPLAIN QUERY PLAN '+oracle.sql(table),
            ('apple OR pear', 100)).fetchall()
        details = [row[-1] for row in plan]
        assert any('VIRTUAL TABLE INDEX 0:M1' in row for row in details)
        assert not any('VIRTUAL TABLE INDEX 0:=M1' in row for row in details)
        assert any('CORRELATED SCALAR SUBQUERY' in row for row in details)
        assert any('SEARCH a USING INTEGER PRIMARY KEY (rowid=?)' in row for row in details)
        filtered = oracle.search('apple pear', table, 5)
        expected = [(i, score) for i, score in zip(global_rank['ids'], global_rank['scores']) if i in eligible]
        assert filtered['ids'] == [r[0] for r in expected]
        assert filtered['scores'] == [r[1] for r in expected]
        # A rebuilt FTS over the subset would change score statistics.
        c = sqlite3.connect(':memory:')
        c.execute('CREATE VIRTUAL TABLE postings USING fts5(body)')
        c.executemany('INSERT INTO postings(rowid,body) VALUES (?,?)', [(int(i), docs[i]) for i in eligible])
        subset_scores = c.execute("SELECT -rank FROM postings WHERE postings MATCH 'apple OR pear' ORDER BY rank,rowid").fetchall()
        assert filtered['scores'] != [r[0] for r in subset_scores]
        empty_hash = hashlib.sha256(b'').hexdigest()
        empty_table = oracle.table({'group': 'unknown'}, 0, empty_hash)
        assert oracle.search('apple', empty_table, 5)['ids'] == []
        assert oracle.search('', None, 5)['ids'] == []
        # Work tables for date predicates are replaced rather than accumulated.
        ids = np.array([2, 3, 4], '<u4')
        oracle.table({'date': {'gte': 0}}, 3, hashlib.sha256(ids.tobytes()).hexdigest())
        oracle.table({'date': {'gte': 100}}, 0, empty_hash)
        assert oracle.connection.execute("SELECT count(*) FROM sqlite_temp_master WHERE name='allowed_work'").fetchone()[0] == 1
    finally:
        oracle.close()
    assert before == (F.identity(path), F.digest(path))


def test_fts_failure_explicit_and_deadline_validated(tmp_path):
    path = tmp_path/'text.db'
    make_fts(path)
    oracle = F.RawFilteredFTS(path, columns(), 3912)
    try:
        failed = oracle.search('apple', 'nonexistent', 5)
        assert failed['status'] == 'error' and 'ids' not in failed
        for timeout in (0, -1, float('inf')):
            with pytest.raises(ValueError):
                oracle.search('apple', None, timeout)
        assert oracle.search('apple', None, 5)['status'] == 'ok'
    finally:
        oracle.close()


def test_fts_timeout_is_not_a_successful_empty_ranking_and_connection_recovers(tmp_path):
    path = tmp_path/'text.db'
    make_fts(path)
    oracle = F.RawFilteredFTS(path, columns(), 3912)
    connection = oracle.connection
    class SlowQuery:
        def execute(self, *_args):
            return connection.execute('WITH RECURSIVE x(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM x WHERE n<100000000) SELECT sum(n) FROM x')
        def set_progress_handler(self, *args):
            return connection.set_progress_handler(*args)
        def interrupt(self):
            connection.interrupt()
    try:
        oracle.connection = SlowQuery()
        result = oracle.search('apple', None, .005)
        assert result['status'] == 'timeout' and 'ids' not in result
        oracle.connection = connection
        assert oracle.search('apple', None, 5)['status'] == 'ok'
    finally:
        oracle.connection = connection
        oracle.close()


def test_cases_require_every_query_without_exclusion():
    cases = [dict(id='x', queries=[dict(query_id='b'), dict(query_id='a')])]
    assert [row['query_id'] for row in F.ordered_cases(cases, ['a', 'b'])[0]['queries']] == ['a', 'b']
    with pytest.raises(ValueError):
        F.ordered_cases(cases, ['a'])
    with pytest.raises(ValueError):
        F.ordered_cases(cases+cases, ['a', 'b'])
