"""Public metadata-stream compilation and exact native eligibility integration."""
import random
import sqlite3

import pytest

from fissiondb import TextIndex
from fissiondb import _text_bmw as reference
from fissiondb import _text_bmw_native as native
from test_text_bmw_native import native_library


@pytest.fixture
def filtered_corpus(tmp_path, native_library):
    rng = random.Random(29117)
    with TextIndex(tmp_path/'text.db', native_library=native_library,
                   cache_bytes=2*1024**2, readers=2,
                   ordered_fields={'n': 'int64', 'x': 'float64', 'date': 'timestamp'}) as index:
        rows = []
        for i in range(401):
            meta = {'tag': ['a', 'b'] if i % 3 == 0 else ['b', 'c'],
                    'group': i % 7, 'legacy': i % 41}
            if i % 11:
                meta.update(n=i-200, x=(i-200)/8, date=(i-200)*1_000_000)
            rows.append((i*5, 'common ' + ' '.join(rng.choices(
                ['red', 'blue', 'green', 'yellow'], k=1+i%31)), meta))
        index.upsert_batch(rows)
        index.rebuild_block_max(block_size=32)
        yield index


def streamed_ids(index, connection, where):
    suffix, params, streams = index._where_plan(where)
    ids = None
    for sql in streams:
        # Numbered placeholders refer to the shared prefix, including holes.
        import re
        named_sql = re.sub(r'\?(\d+)', r':p\1', sql)
        group = {row[0] for row in connection.execute(
            named_sql, {'p'+str(i+1): value for i, value in enumerate(params)})}
        ids = group if ids is None else ids & group
    expected = {row[0] for row in connection.execute(
        'SELECT id FROM documents AS postings WHERE 1' + suffix, params)}
    if ids is None:
        ids = {row[0] for row in connection.execute('SELECT id FROM documents')}
    assert ids == expected
    return suffix, params, streams


@pytest.mark.parametrize('where', [None, {}, {'tag': 'a'}, {'tag': ['a', 'b']},
    {'tag': {'in': ['a', 'a', 'c']}}, {'tag': {'exists': True}}, {'absent': ('exists',)},
    {'tag': []}, {'tag': [], 'group': 2}, {'group': 1, 'tag': []},
    {'legacy': ('range', 3, 35)}, {'group': [1, 4], 'tag': 'a'},
    {'n': {}}, {'n': {'gt': 2, 'lte': 2}}, {'n': {'range': [30, -30]}},
    {'n': {'gte': -100, 'lt': 100}}, {'x': {'gte': -0.0, 'lte': 0.0}},
    {'date': {'gt': -1_000_000, 'lt': 13_000_001}},
    {'tag': ['a', 'b'], 'n': {'lt': 100}, 'date': {'gte': -50_000_000}},
    {'group': 4, 'n': {'range': [-200, 200]}, 'x': {'gt': -10}},
    {'tag': 'apostrophe\' ?1 SQL-looking value'}])
def test_streams_and_public_search_preserve_exact_results(filtered_corpus, where):
    index = filtered_corpus
    with index._lease() as connection:
        streamed_ids(index, connection, where)
    for mode in ('any', 'all'):
        expected = index.search('red common blue', where=where, mode=mode,
                                top_k=100, backend='fts5')
        actual = index.search('red common blue', where=where, mode=mode,
                              top_k=100, backend='block-max-wand-native')
        assert actual[:2] == expected[:2]
        if where:
            assert actual[2]['filter_blocks'] == 0
            assert actual[2]['filter_mode'] == 1
            assert actual[2]['filter_prepare_bytes'] <= 32*1024**2


def test_random_combined_predicates(filtered_corpus):
    index = filtered_corpus
    rng = random.Random(6623)
    for _ in range(40):
        lo, hi = rng.randrange(-300, 300), rng.randrange(-300, 300)
        where = {'tag': rng.sample(['a', 'b', 'c'], rng.randrange(4)),
                 'group': rng.randrange(7), 'n': {'gte': lo, 'lt': hi}}
        with index._lease() as connection:
            streamed_ids(index, connection, where)
        fast = index.search('red blue common', where=where, top_k=37)
        truth = index.search('red blue common', where=where, top_k=37, backend='fts5')
        assert fast[:2] == truth[:2]


def test_stream_query_plan_uses_category_covering_index(filtered_corpus):
    index = filtered_corpus
    with index._lease() as connection:
        _, params, streams = index._where_plan({'tag': ['a', 'b']})
        import re
        sql = re.sub(r'\?(\d+)', r':p\1', streams[0])
        plan = ' '.join(row[-1] for row in connection.execute('EXPLAIN QUERY PLAN '+sql,
                        {'p'+str(i+1): value for i, value in enumerate(params)}))
        assert 'COVERING INDEX metadata_by_key' in plan
        assert 'CORRELATED' not in plan and 'TEMP B-TREE' not in plan


def test_sparse_ids_and_multiple_groups_use_exact_fallback(tmp_path, native_library):
    with TextIndex(tmp_path/'sparse.db', native_library=native_library,
                   ordered_fields={'n': 'int64'}) as index:
        index.upsert_batch([(0, 'red common', {'tag': 'yes', 'n': 1}),
            (2**32-2, 'red red common', {'tag': 'yes', 'n': 2}),
            (100, 'blue common', {'tag': 'no', 'n': 1})])
        index.rebuild_block_max(block_size=16)
        for where in ({'tag': 'yes'}, {'tag': 'yes', 'n': {'lt': 2}}):
            fast = index.search('red common', where=where)
            assert fast[:2] == index.search('red common', where=where, backend='fts5')[:2]
            assert fast[2]['filter_mode'] == (2 if len(where) == 1 else 3)
            assert fast[2]['filter_prepare_bytes'] <= 32*1024**2


def test_precomputed_set_is_local_to_same_read_snapshot(filtered_corpus):
    index = filtered_corpus
    where = {'group': 1, 'n': {'gt': 0}}
    with index._lease() as connection:
        suffix, params, streams = index._where_plan(where)
        snapshot = reference.state(connection)
        before = native.search(connection, '"common"', 'any', 100, suffix, params,
                               snapshot, filter_streams=streams)
        changed = before[0][0]
        index.upsert(changed, 'common common', {'group': 4, 'n': 1})
        index.upsert(50000, 'common', {'group': 1, 'n': 5})
        index.delete(before[0][-1])
        during = native.search(connection, '"common"', 'any', 100, suffix, params,
                               snapshot, filter_streams=streams)
        assert before[:2] == during[:2]
    after = index.search('common', where=where, top_k=100)
    assert after[:2] == index.search('common', where=where, top_k=100, backend='fts5')[:2]
    assert changed not in after[0] and 50000 in after[0]


def test_plan_encoding_bounds():
    for bad in ([], ['x']*33, [''], ['SELECT\0'], ['x'*(128*1024)]):
        with pytest.raises(ValueError):
            native._filter_plan(bad)


def test_legacy_library_remains_supported(filtered_corpus):
    index = filtered_corpus
    with index._lease() as connection:
        connection.create_function('fission_bmw_filter_version', 0, lambda: 0)
        suffix, params, streams = index._where_plan({'tag': 'a'})
        state = reference.state(connection)
        plain = native.search(connection, '"common"', 'any', 10, suffix, params, state)
        result = native.search(connection, '"common"', 'any', 10, suffix, params, state,
                               filter_streams=streams)
        assert result == plain


def test_switching_library_resets_optional_capability(filtered_corpus, tmp_path):
    """Legacy extensions don't unregister functions registered by newer ones."""
    other = tmp_path/'older.so'
    other.write_bytes(b'loader test fixture')
    with filtered_corpus._lease() as connection:
        assert connection.execute('SELECT fission_bmw_filter_version()').fetchone()[0] == 1

        class LegacyLoader:
            def __getattr__(self, name):
                return getattr(connection, name)

            def load_extension(self, path):
                # An old module registers protocol v1 but has no optional
                # capability function. Leave everything else untouched.
                assert path == str(other)
                connection.create_function('fission_bmw_version', 0, lambda: 1)

        native.install(LegacyLoader(), other)
        assert connection.execute('SELECT fission_bmw_filter_version()').fetchone()[0] == 0
