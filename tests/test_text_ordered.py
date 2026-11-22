"""Exact scalar/date filtering and native dispatch, without decimal quantization."""
import datetime as dt
import importlib.util
import math
import os
from pathlib import Path
import sqlite3
import sys
import types

import pytest

from fissiondb import TextBatchError, TextIndex, reciprocal_rank_fusion
from fissiondb import _ordered_meta as ordered
from fissiondb.metatypes import FloatSpec


@pytest.fixture(params=['fts5', 'block-max-wand', 'block-max-wand-native'])
def backend(request):
    if request.param.endswith('-native') and not os.environ.get('FISSIONDB_TEXT_NATIVE_LIBRARY'):
        pytest.skip('Set FISSIONDB_TEXT_NATIVE_LIBRARY to test the compiled native backend')
    return request.param


def open_index(path, **kw):
    if os.environ.get('FISSIONDB_TEXT_NATIVE_LIBRARY'):
        kw.setdefault('native_library', os.environ['FISSIONDB_TEXT_NATIVE_LIBRARY'])
    return TextIndex(path, cache_bytes=2*1024**2, readers=1, **kw)


def query(index, backend, where):
    return index.search('word', top_k=100, where=where, backend=backend)[0]


def test_int64_exact_boundaries_and_missing(tmp_path, backend):
    values = [-(1 << 63), -(1 << 53)-1, -1, 0, 1, (1 << 53)+1, (1 << 63)-1]
    with open_index(tmp_path/'text.db', ordered_fields={'n': 'int64'}) as t:
        t.upsert_batch((i, 'word', {'n': v, 'category': 'a' if i % 2 else 'b'}) for i, v in enumerate(values))
        t.upsert(7, 'word', {'n': None})
        t.upsert(8, 'word', {})
        t.rebuild_block_max()
        cases = [({'lt': 0}, [0,1,2]), ({'<=': 0}, [0,1,2,3]),
                 ({'>': 0}, [4,5,6]), ({'gte': (1 << 53)+1}, [5,6]),
                 ({'eq': -(1 << 53)-1}, [1]), ({'==': (1 << 63)-1}, [6]),
                 ({'gt': (1 << 63)-1}, []), ({'lt': -(1 << 63)}, []),
                 ({'range': [-1,1]}, [2,3,4]), ({'range': [1,-1]}, []),
                 ({'gt': 0, 'lte': 0}, []), ({'gte': 0, '>': 0, 'lt': 2}, [4]),
                 ({}, list(range(7)))]
        for condition, expected in cases:
            assert query(t, backend, {'n': condition}) == expected
        assert query(t, backend, {'n': {'gte': 0}, 'category': 'a'}) == [3,5]
        with t._lease() as c:
            rows = c.execute('SELECT key,typeof(key),length(key) FROM ordered_values ORDER BY key').fetchall()
            assert [x[0] for x in rows] == [ordered.key(v, 'int64') for v in values]
            assert all(x[1:] == ('blob', 8) for x in rows)


def test_float64_exact_keys_signed_zero_and_subnormal(tmp_path, backend):
    values = [-sys.float_info.max, -1.0, -math.ulp(0.0), -0.0, 0.0, math.ulp(0.0), 1.0, sys.float_info.max]
    with open_index(tmp_path/'text.db', ordered_fields={'x': 'float64'}) as t:
        t.upsert_batch((i, 'word', {'x': v}) for i, v in enumerate(values))
        t.rebuild_block_max()
        assert query(t, backend, {'x': {'lt': 0}}) == [0,1,2]
        assert query(t, backend, {'x': {'eq': -0.0}}) == [3,4]
        assert query(t, backend, {'x': {'gt': 0, 'lt': 1}}) == [5]
        assert query(t, backend, {'x': {'range': [-sys.float_info.max, sys.float_info.max]}}) == list(range(8))
        assert ordered.key(-0.0, 'float64') == ordered.key(0.0, 'float64')


def test_timestamp_offsets_microseconds_and_pre_epoch(tmp_path, backend):
    values = ['1969-12-31T23:59:59.999999Z', '1970-01-01T00:00:00Z',
              '2026-01-01T00:00:00Z', '2026-01-01T01:00:00+01:00',
              dt.datetime(2026,1,1,0,0,0,1,tzinfo=dt.timezone.utc)]
    with open_index(tmp_path/'text.db', ordered_fields={'date': 'timestamp'}) as t:
        t.upsert_batch((i, 'word', {'date': v}) for i, v in enumerate(values))
        t.rebuild_block_max()
        assert query(t, backend, {'date': {'lt': 0}}) == [0]
        assert query(t, backend, {'date': {'eq': '2026-01-01T00:00:00Z'}}) == [2,3]
        assert query(t, backend, {'date': {'gt': '2026-01-01T00:00:00Z'}}) == [4]
        assert query(t, backend, {'date': {'gte': -1, 'lt': 1}}) == [0,1]


@pytest.mark.parametrize('kind,value', [
    ('int64', True), ('int64', 1.0), ('int64', 1 << 63), ('int64', -(1 << 63)-1),
    ('float64', float('nan')), ('float64', float('inf')), ('float64', -float('inf')),
    ('float64', True), ('float64', '1.2'), ('float64', (1 << 53)+1),
    ('timestamp', '2026-01-01'), ('timestamp', '2026-01-01T00:00:00'),
    ('timestamp', '2026-01-01T00:00:00.1234567Z'),
    ('timestamp', dt.datetime(2026,1,1)), ('timestamp', 1.0), ('timestamp', True),
])
def test_invalid_values_fail_before_mutation(tmp_path, kind, value):
    with open_index(tmp_path/'text.db', ordered_fields={'f': kind}) as t:
        with pytest.raises(TextBatchError):
            t.upsert(1, 'word', {'f': value})
        assert t.stats()['documents'] == 0
        with pytest.raises((ValueError, TypeError)):
            t.search('word', where={'f': {'eq': value}})


@pytest.mark.parametrize('condition', [{'approx': 1}, {'range': [1]}, {'range': [1,2,3]},
                                      {'gt': None}, {'eq': None}])
def test_bad_conditions_are_rejected(tmp_path, condition):
    with open_index(tmp_path/'text.db', ordered_fields={'f': 'int64'}) as t:
        with pytest.raises((ValueError, TypeError)):
            t.search('word', where={'f': condition})


def test_schema_persists_and_changes_only_while_empty(tmp_path):
    path = tmp_path/'text.db'
    with open_index(path, ordered_fields={'n': 'int64', 'date': 'date'}) as t:
        t.upsert(1, 'word', {'n': -(1 << 63)})
        assert t._writer.execute('PRAGMA user_version').fetchone()[0] == 2
    with open_index(path) as t:
        assert dict(t.ordered_fields) == {'n': 'int64', 'date': 'timestamp'}
        assert t.search('word', where={'n': {'eq': -(1 << 63)}})[0] == [1]
    for schema in ({}, {'n': 'float64'}, {'n': 'int64', 'date': 'timestamp', 'extra': 'int64'}):
        with pytest.raises(ValueError, match='empty'):
            open_index(path, ordered_fields=schema)
    with open_index(path) as t:
        t.delete(1)
    with open_index(path, ordered_fields={'price': 'float64'}) as t:
        t.upsert(1, 'word', {'price': -0.5})
        assert t.search('word', where={'price': {'lt': 0}})[0] == [1]


def test_legacy_nonempty_index_cannot_reinterpret_existing_metadata(tmp_path):
    path = tmp_path/'text.db'
    with open_index(path) as t:
        t.upsert(1, 'word', {'n': 123})
    with pytest.raises(ValueError, match='empty'):
        open_index(path, ordered_fields={'n': 'int64'})
    with open_index(path) as t:
        assert t._writer.execute('PRAGMA user_version').fetchone()[0] == 1
        assert t.search('word', where={'n': 123})[0] == [1]


def test_old_open_handle_rejects_schema_change_and_same_snapshot_survives(tmp_path):
    path = tmp_path/'text.db'
    with open_index(path) as stale:
        with stale._lease() as snapshot:
            assert stale._search(snapshot, 'word', 10, None, 'any', 'fts5')[0] == []
            with open_index(path, ordered_fields={'n': 'int64'}) as fresh:
                fresh.upsert(1, 'word', {'n': -1})
            # A transaction predating publication keeps a coherent old schema.
            assert stale._search(snapshot, 'word', 10, None, 'any', 'fts5')[0] == []
        with pytest.raises(RuntimeError, match='reopen'):
            stale.search('word')
        with pytest.raises(TextBatchError) as exc:
            stale.upsert(2, 'word', {'n': 1})
        assert isinstance(exc.value.__cause__, RuntimeError)
        with pytest.raises(RuntimeError, match='reopen'):
            stale.delete(1)
    with open_index(path) as fresh:
        assert fresh.search('word', where={'n': {'lt': 0}})[0] == [1]


def test_schema_conflicts_invalid_names_and_types(tmp_path):
    for i, fields in enumerate(({'x': 'bad'}, {'x': True}, {'bad name': 'int64'}, [])):
        with pytest.raises(ValueError):
            open_index(tmp_path/f'bad{i}.db', ordered_fields=fields)
    with pytest.raises(ValueError, match='FloatSpec'):
        open_index(tmp_path/'conflict.db', ordered_fields={'x': 'float64'}, float_specs={'x': FloatSpec(2)})


def test_ordered_update_delete_none_and_rollback_are_atomic(tmp_path, backend):
    with open_index(tmp_path/'text.db', ordered_fields={'n': 'int64'}) as t:
        t.upsert(1, 'word', {'n': -10})
        t.rebuild_block_max()
        t.upsert(1, 'word', {'n': 10})  # Same body, changed ordered metadata.
        assert query(t, backend, {'n': {'lt': 0}}) == []
        assert query(t, backend, {'n': {'gt': 0}}) == [1]
        with pytest.raises(TextBatchError):
            t.upsert_batch([(1, 'different', {'n': 20}), (2, 'word', {'n': 1.5})])
        assert query(t, backend, {'n': {'eq': 10}}) == [1]
        assert t.search('different', backend=backend)[0] == []
        t.upsert(1, 'word', {'n': None})
        assert query(t, backend, {'n': {}}) == []
        t.upsert(1, 'word', {'n': 1})
        assert t.delete(1)
        with t._lease() as c:
            assert c.execute('SELECT count(*) FROM ordered_values').fetchone()[0] == 0
            assert c.execute('PRAGMA foreign_key_check').fetchall() == []


def test_filter_before_topk_and_bounded_sql_shape(tmp_path, backend):
    with open_index(tmp_path/'text.db', ordered_fields={'n': 'int64'}) as t:
        t.upsert_batch((i, 'word', {'n': i}) for i in range(150))
        t.rebuild_block_max(block_size=16)
        assert t.search('word', top_k=1, where={'n': {'gte': 149}}, backend=backend)[0] == [149]
        suffix, params = t._where({'n': {'range': [-(1 << 63), (1 << 63)-1]}})
        assert suffix.count('?') == len(params) == 3  # Never expand numeric ranges to key lists.
        assert all(isinstance(v, bytes) and len(v) == 8 for v in params[1:])


def test_ordered_reader_keeps_same_snapshot_during_update_and_delete(tmp_path, backend):
    with open_index(tmp_path/'text.db', ordered_fields={'n': 'int64'}) as t:
        t.upsert(1, 'word', {'n': -1})
        t.rebuild_block_max()
        with t._lease() as c:
            before = t._search(c, 'word', 10, {'n': {'lt': 0}}, 'any', backend)
            assert before[0] == [1]
            t.upsert(1, 'word', {'n': 1})
            assert t._search(c, 'word', 10, {'n': {'lt': 0}}, 'any', backend)[:2] == before[:2]
            t.delete(1)
            assert t._search(c, 'word', 10, {'n': {'lt': 0}}, 'any', backend)[:2] == before[:2]
        assert query(t, backend, {'n': {}}) == []


def test_category_mapping_syntax_combines_with_exact_numeric_filter(tmp_path, backend):
    with open_index(tmp_path/'text.db', ordered_fields={'n': 'int64'}) as t:
        t.upsert_batch([(0, 'word', {'cat': 'a', 'n': -1}),
                        (1, 'word', {'cat': 'b', 'n': 1}),
                        (2, 'word', {'cat': 'a', 'n': 2}), (3, 'word', {'n': 3})])
        t.rebuild_block_max()
        assert query(t, backend, {'cat': {'eq': 'a'}}) == [0,2]
        assert query(t, backend, {'cat': {'in': ['a','b']}, 'n': {'gt': 0}}) == [1,2]
        assert query(t, backend, {'cat': {'exists': True}}) == [0,1,2]
        assert query(t, backend, {'cat': {'in': []}}) == []
        for condition in ({'lt': 3}, {'eq': ['a','b']}, {'in': 'a'}, {'exists': False}):
            with pytest.raises(ValueError):
                query(t, backend, {'cat': condition})


def test_total_filter_parameter_budget_matches_every_backend(tmp_path, backend):
    with open_index(tmp_path/'text.db', ordered_fields={'n': 'int64'}) as t:
        t.upsert(0, 'word', {'n': 0})
        t.rebuild_block_max()
        where = {f'cat{i}': {'in': [f'v{j}' for j in range(256)]} for i in range(16)}
        where['n'] = {'range': [-1, 1]}
        with pytest.raises(ValueError, match='4096 total'):
            query(t, backend, where)
        where['cat0'] = {'in': [f'v{j}' for j in range(253)]}
        assert len(t._where(where)[1]) == 4096
        assert query(t, backend, where) == []


def test_exact_parser_parity_with_static_range_api():
    path = Path(__file__).resolve().parents[1]/'experiments/residual_cascade/range_api.py'
    spec = importlib.util.spec_from_file_location('ordered_static_oracle', path)
    api = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(api)
    cases = {'int64': [-(1 << 63), -1, 0, (1 << 53)+1, (1 << 63)-1],
             'float64': [-sys.float_info.max, -math.ulp(0.0), -0., 0., math.ulp(0.0), sys.float_info.max],
             'timestamp': [-1, 0, '2026-01-01T01:00:00.000001+01:00']}
    for kind, values in cases.items():
        for value in values:
            raw = api.bound_bits(value, kind)
            if kind == 'float64':
                expected = (~raw & ((1 << 64)-1)) if raw & (1 << 63) else raw ^ (1 << 63)
            else:
                expected = raw ^ (1 << 63)
            assert int.from_bytes(ordered.key(value, kind), 'big') == expected
        for condition in ({}, {'gte': values[0]}, {'lt': values[-1]},
                          {'range': [values[-1], values[0]]}, {'eq': values[1]}):
            low, li, high, hi = ordered.bounds(condition, kind)
            pred = api.predicate(1, kind, condition)
            assert (low is not None) == bool(pred.flags & api.LOWER)
            assert (high is not None) == bool(pred.flags & api.UPPER)
            assert li == bool(pred.flags & api.LOWER_INCLUSIVE)
            assert hi == bool(pred.flags & api.UPPER_INCLUSIVE)


def test_native_dispatch_explicit_library_and_auto_preference(tmp_path, monkeypatch):
    library = tmp_path/'native.so'; library.write_bytes(b'dispatch fixture')
    calls = []
    def install(c, path):
        calls.append(('install', path))
    def search(c, expression, mode, top_k, suffix, params, snapshot, *, library, filter_streams=None):
        assert filter_streams and 'SELECT ov.doc_id' in filter_streams[0]
        calls.append(('search', library, params))
        return [7], [1.5], {'blocks_decoded': 0}
    fake = types.ModuleType('fissiondb._text_bmw_native')
    fake.install, fake.search = install, search
    monkeypatch.setitem(sys.modules, 'fissiondb._text_bmw_native', fake)
    import fissiondb
    monkeypatch.setattr(fissiondb, '_text_bmw_native', fake, raising=False)
    with open_index(tmp_path/'text.db', native_library=library, ordered_fields={'n': 'int64'}) as t:
        t.upsert(7, 'word', {'n': -1}); t.rebuild_block_max()
        for backend in ('auto', 'block-max-wand-native'):
            result = t.search('word', where={'n': {'lt': 0}}, backend=backend)
            assert result[:2] == ([7], [1.5])
            assert result[2]['backend'] == 'block-max-wand-native'
        assert any(isinstance(p, bytes) for p in calls[-1][2])
        assert sum(c[0] == 'install' for c in calls) == 1
    with open_index(tmp_path/'plain.db', native_library=None) as t:
        with pytest.raises(RuntimeError, match='native_library'):
            t.search('word', backend='block-max-wand-native')


def test_native_configuration_missing_file_fails_early(tmp_path):
    with pytest.raises(FileNotFoundError):
        open_index(tmp_path/'text.db', native_library=tmp_path/'missing.so')
    assert not (tmp_path/'text.db').exists()


def test_hybrid_requires_matching_ordered_schema_and_bound_generation(tmp_path):
    calls = []
    class Query:
        rerank = 400
        index = types.SimpleNamespace(float_specs={})
        expected_text_generation = None
        def search(self, vector, **kwargs):
            calls.append(kwargs)
            return [1], [1.0], {}
    vector_query = Query()
    with open_index(tmp_path/'text.db', ordered_fields={'n': 'int64'}) as t:
        t.upsert(1, 'word', {'n': -1})
        t.rebuild_block_max()
        with pytest.raises(ValueError, match='declarations'):
            t.hybrid_search(vector_query, None, 'word', rank_window=10)
        vector_query.index.ordered_fields = {'n': 'float64'}
        with pytest.raises(ValueError, match='declarations'):
            t.hybrid_search(vector_query, None, 'word', rank_window=10)
        assert calls == []
        vector_query.index.ordered_fields = {'n': 'int64'}
        vector_query.expected_text_generation = t.stats()['generation']
        assert t.hybrid_search(vector_query, None, 'word', rank_window=10)[0] == [1]
        assert len(calls) == 1
        t.upsert(1, 'word', {'n': 1})
        with pytest.raises(RuntimeError, match='generation'):
            t.hybrid_search(vector_query, None, 'word', rank_window=10)
        assert len(calls) == 1  # A stale bound must fail before any vector search.
