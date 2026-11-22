"""Explicit covering-index build: physical-only publication and exact filtering."""
import datetime as dt
import re
import sqlite3
import threading

import pytest

from fissiondb import TextBatchError
from fissiondb import _text_bmw
from test_text_ordered import backend, open_index


INDEX = 'ordered_values_by_range'


def object_rows(c):
    return c.execute('SELECT type,name,tbl_name,sql FROM main.sqlite_master '
                     'WHERE name=? COLLATE NOCASE', (INDEX,)).fetchall()


def logical_state(t):
    with t._lease() as c:
        return (c.execute('PRAGMA user_version').fetchone()[0],
                c.execute("SELECT value FROM config WHERE key='generation'").fetchone()[0],
                _text_bmw.state(c),
                c.execute('SELECT doc_id,field,key FROM ordered_values ORDER BY doc_id,field').fetchall())


def stream_plan(t, c, where):
    _, params, streams = t._where_plan(where)
    assert len(streams) == 1
    sql = re.sub(r'\?(\d+)', r':p\1', streams[0])
    bindings = {'p' + str(i + 1): value for i, value in enumerate(params)}
    return [row[-1] for row in c.execute('EXPLAIN QUERY PLAN ' + sql, bindings)]


def test_explicit_idempotent_build_on_existing_schema_two(tmp_path):
    path = tmp_path / 'existing.db'
    with open_index(path, ordered_fields={'number': 'int64'}) as t:
        t.upsert_batch((i, 'word', {'number': i - 50}) for i in range(100))
        t.rebuild_block_max(block_size=16)
        assert not object_rows(t._writer)
        t.search('word', where={'number': {'gt': 0}})
        assert not object_rows(t._writer)
    with open_index(path) as t:
        assert not object_rows(t._writer)  # Opening an old database does not build.
        before = logical_state(t)
        assert before[0] == 2
        assert t.build_ordered_index() is True
        assert logical_state(t) == before
        cookie = t._writer.execute('PRAGMA schema_version').fetchone()[0]
        assert t.build_ordered_index() is False
        assert t._writer.execute('PRAGMA schema_version').fetchone()[0] == cookie
        assert logical_state(t) == before
        with t._lease() as c:
            plan = stream_plan(t, c, {'number': {'gt': 0, 'lte': 10}})
            assert any('SEARCH' in row and 'COVERING INDEX ordered_values_by_range' in row for row in plan)
            assert not any('TEMP B-TREE' in row or 'SCAN ordered_values' in row for row in plan)
    with open_index(path) as t:
        assert t.build_ordered_index() is False
        assert logical_state(t) == before


@pytest.mark.parametrize('ordered', [None, {}])
def test_missing_ordered_schema_rejected(tmp_path, ordered):
    with open_index(tmp_path / 'plain.db', ordered_fields=ordered) as t:
        before = t._writer.execute('PRAGMA user_version').fetchone()[0]
        with pytest.raises(ValueError, match='ordered_fields'):
            t.build_ordered_index()
        assert not t._writer.in_transaction and not object_rows(t._writer)
        assert t._writer.execute('PRAGMA user_version').fetchone()[0] == before


def test_declared_but_missing_storage_is_rejected(tmp_path):
    with open_index(tmp_path / 'missing.db', ordered_fields={'n': 'int64'}) as t:
        t._writer.execute('DROP TABLE ordered_values')
        with pytest.raises(ValueError, match='storage'):
            t.build_ordered_index()
        assert not t._writer.in_transaction and not object_rows(t._writer)


@pytest.mark.parametrize('definition', [
    'CREATE TABLE ordered_values_by_range (a)',
    'CREATE VIEW ordered_values_by_range AS SELECT 1',
    'CREATE TRIGGER ordered_values_by_range AFTER INSERT ON documents BEGIN SELECT 1; END',
    'CREATE INDEX ordered_values_by_range ON documents(id)',
    'CREATE INDEX ordered_values_by_range ON ordered_values(field,doc_id,key)',
    'CREATE INDEX ordered_values_by_range ON ordered_values(field,key)',
    'CREATE UNIQUE INDEX ordered_values_by_range ON ordered_values(field,key,doc_id)',
    'CREATE INDEX ordered_values_by_range ON ordered_values(field,key DESC,doc_id)',
    'CREATE INDEX ordered_values_by_range ON ordered_values(field COLLATE NOCASE,key,doc_id)',
    "CREATE INDEX ordered_values_by_range ON ordered_values(field,key,doc_id) WHERE field='n'",
    'CREATE INDEX ordered_values_by_range ON ordered_values(lower(field),key,doc_id)',
    'CREATE INDEX ORDERED_VALUES_BY_RANGE ON ordered_values(doc_id)',
])
def test_conflicting_named_objects_are_preserved_and_rejected(tmp_path, definition):
    with open_index(tmp_path / 'collision.db', ordered_fields={'n': 'int64'}) as t:
        t.upsert(1, 'word', {'n': 2})
        t.rebuild_block_max()
        t._writer.execute(definition)
        before, objects = logical_state(t), object_rows(t._writer)
        with pytest.raises(ValueError, match='Conflicting ordered_values_by_range'):
            t.build_ordered_index()
        assert not t._writer.in_transaction
        assert object_rows(t._writer) == objects
        assert logical_state(t) == before


def test_equivalent_index_name_is_case_insensitive(tmp_path):
    with open_index(tmp_path / 'uppercase.db', ordered_fields={'n': 'int64'}) as t:
        t._writer.execute('CREATE INDEX ORDERED_VALUES_BY_RANGE ON ordered_values(field,key,doc_id)')
        assert t.build_ordered_index() is False


def test_index_preserves_all_scalar_boundaries_and_missing_values(tmp_path, backend):
    values = [-(1 << 63), -(1 << 53)-1, -1, 0, 1, (1 << 53)+1, (1 << 63)-1]
    floats = [-1e300, -1.0, -5e-324, -0.0, 5e-324, 1.0, 1e300]
    dates = [-1, 0, 1, 2, 3, 4, 5]
    with open_index(tmp_path / 'bounds.db', ordered_fields={
            'n': 'int64', 'x': 'float64', 'date': 'timestamp'}) as t:
        t.upsert_batch((i, 'word', {'n': n, 'x': x, 'date': d})
                       for i, (n, x, d) in enumerate(zip(values, floats, dates)))
        t.upsert(7, 'word', {'n': None, 'x': None, 'date': None})
        t.upsert(8, 'word', {})
        t.rebuild_block_max(block_size=16)
        predicates = [
            ({'n': {'lt': 0}}, [0, 1, 2]), ({'n': {'lte': 0}}, [0, 1, 2, 3]),
            ({'n': {'gt': 0}}, [4, 5, 6]), ({'n': {'gte': 0}}, [3, 4, 5, 6]),
            ({'n': {'eq': (1 << 53)+1}}, [5]), ({'n': {'range': [-1, 1]}}, [2, 3, 4]),
            ({'n': {'gt': (1 << 63)-1}}, []), ({'n': {'lt': -(1 << 63)}}, []),
            ({'n': {'gt': 0, 'lte': 0}}, []), ({'n': {}}, list(range(7))),
            ({'x': {'lt': 0}}, [0, 1, 2]), ({'x': {'eq': 0.0}}, [3]),
            ({'x': {'gt': 0, 'lt': 1}}, [4]), ({'x': {'range': [-1.0, 1.0]}}, [1, 2, 3, 4, 5]),
            ({'x': {'range': [1, -1]}}, []), ({'x': {}}, list(range(7))),
            ({'date': {'lt': '1970-01-01T00:00:00Z'}}, [0]),
            ({'date': {'eq': '1970-01-01T01:00:00+01:00'}}, [1]),
            ({'date': {'gt': 0, 'lte': 2}}, [2, 3]),
            ({'date': {'gte': -1, 'lt': 1}}, [0, 1]),
            ({'date': {'eq': dt.datetime(1970, 1, 1, 0, 0, 0, 1, tzinfo=dt.timezone.utc)}}, [2]),
            ({'date': {}}, list(range(7))),
            ({'n': {'gte': 0}, 'x': {'lt': 1}, 'date': {'gt': 2}}, [4]),
        ]
        baseline = [t.search('word', top_k=100, where=where, backend=backend)[:2]
                    for where, _ in predicates]
        assert t.build_ordered_index() is True
        for (where, expected), before in zip(predicates, baseline):
            result = t.search('word', top_k=100, where=where, backend=backend)
            assert result[0] == expected
            assert result[:2] == before


def test_live_upsert_delete_and_failed_batch_maintain_index(tmp_path, backend):
    with open_index(tmp_path / 'live.db', ordered_fields={'n': 'int64'}) as t:
        t.upsert_batch([(0, 'word', {'n': -1}), (1, 'word', {'n': 1})])
        t.rebuild_block_max(block_size=16)
        t.build_ordered_index()
        t.upsert(0, 'word', {'n': 2})
        t.upsert(2, 'word', {'n': -2})
        assert t.search('word', where={'n': {'lt': 0}}, backend=backend)[0] == [2]
        assert t.search('word', where={'n': {'gte': 1}}, backend=backend)[0] == [0, 1]
        t.delete(1)
        t.upsert(0, 'word', {'n': None})
        assert t.search('word', where={'n': {}}, backend=backend)[0] == [2]
        with pytest.raises(TextBatchError):
            t.upsert_batch([(2, 'word', {'n': 9}), (3, 'word', {'n': 1.5})])
        assert t.search('word', where={'n': {'lt': 0}}, backend=backend)[0] == [2]
        assert t.build_ordered_index() is False
        with t._lease() as c:
            assert c.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
            assert c.execute('PRAGMA foreign_key_check').fetchall() == []


def test_cancellation_rolls_back_and_connection_recovers(tmp_path):
    with open_index(tmp_path / 'cancel.db', ordered_fields={'n': 'int64'}) as t:
        t.upsert_batch((i, 'word', {'n': i}) for i in range(5000))
        t.rebuild_block_max()
        before = logical_state(t)
        creating, cancelled = [False], [False]

        def trace(sql):
            if sql.startswith('CREATE INDEX main.ordered_values_by_range'):
                creating[0] = True

        def progress():
            if creating[0] and not cancelled[0]:
                cancelled[0] = True
                return 1
            return 0

        t._writer.set_trace_callback(trace)
        t._writer.set_progress_handler(progress, 10)
        try:
            with pytest.raises(sqlite3.OperationalError, match='interrupted'):
                t.build_ordered_index()
        finally:
            t._writer.set_trace_callback(None)
            t._writer.set_progress_handler(None, 0)
        assert cancelled[0] and not t._writer.in_transaction
        assert not object_rows(t._writer)
        assert logical_state(t) == before
        assert t.build_ordered_index() is True
        assert logical_state(t) == before


def test_reader_snapshot_survives_concurrent_publication(tmp_path):
    with open_index(tmp_path / 'reader.db', ordered_fields={'n': 'int64'}) as t:
        t.upsert_batch((i, 'word', {'n': i}) for i in range(100))
        t.rebuild_block_max()
        errors, outcomes = [], []
        with t._lease() as c:
            before = t._search(c, 'word', 100, {'n': {'gte': 70}}, 'any', 'fts5')[:2]
            assert not object_rows(c)

            def build():
                try:
                    outcomes.append(t.build_ordered_index())
                except BaseException as error:
                    errors.append(error)

            worker = threading.Thread(target=build)
            worker.start()
            worker.join(timeout=10)
            assert not worker.is_alive() and not errors and outcomes == [True]
            assert not object_rows(c)
            assert t._search(c, 'word', 100, {'n': {'gte': 70}}, 'any', 'fts5')[:2] == before
        with t._lease() as c:
            assert object_rows(c)
        assert t.search('word', top_k=100, where={'n': {'gte': 70}}, backend='fts5')[:2] == before


def test_stale_handle_fails_before_build(tmp_path):
    path = tmp_path / 'stale.db'
    with open_index(path, ordered_fields={'n': 'int64'}) as stale:
        with open_index(path, ordered_fields={'x': 'float64'}):
            pass
        with pytest.raises(RuntimeError, match='reopen'):
            stale.build_ordered_index()
        assert not stale._writer.in_transaction and not object_rows(stale._writer)


def test_close_waits_for_build_and_closed_handle_rejects_build(tmp_path):
    t = open_index(tmp_path / 'close.db', ordered_fields={'n': 'int64'})
    t.upsert_batch((i, 'word', {'n': i}) for i in range(1000))
    entered, release, closed = threading.Event(), threading.Event(), threading.Event()
    errors, outcomes = [], []

    def trace(sql):
        if sql.startswith('CREATE INDEX main.ordered_values_by_range'):
            entered.set()
            if not release.wait(timeout=10):
                errors.append(RuntimeError('Timed out waiting to release the test build'))

    def build():
        try:
            outcomes.append(t.build_ordered_index())
        except BaseException as error:
            errors.append(error)

    def close():
        t.close()
        closed.set()

    t._writer.set_trace_callback(trace)
    builder = threading.Thread(target=build)
    closer = threading.Thread(target=close)
    builder.start()
    try:
        assert entered.wait(timeout=10)
        closer.start()
        with t._condition:
            assert not closed.is_set() and t._active == 1
    finally:
        release.set()
        builder.join(timeout=10)
        if closer.ident is not None:
            closer.join(timeout=10)
        t.close()
    assert not builder.is_alive() and not closer.is_alive() and not errors
    assert closed.is_set() and outcomes == [True]
    with pytest.raises(RuntimeError, match='closed'):
        t.build_ordered_index()
