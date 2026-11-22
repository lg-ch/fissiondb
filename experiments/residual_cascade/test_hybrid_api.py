"""Real cascade + disk BM25: independent lists, exact prefilters and snapshots."""
import importlib.util
from pathlib import Path
import sys

import numpy as np
import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / 'scripts'))
from fissiondb import TextIndex, reciprocal_rank_fusion
from hybrid_api import StaticCascadeQuery

spec = importlib.util.spec_from_file_location('hybrid_ranges_fixture', HERE / 'test_static_ranges.py')
RANGE = importlib.util.module_from_spec(spec)
spec.loader.exec_module(RANGE)
BASE = RANGE.BASE
libraries, source, built = BASE.libraries, BASE.source, BASE.built
range_columns = RANGE.range_columns


@pytest.fixture(scope='module')
def text_corpus(range_columns, tmp_path_factory):
    path = tmp_path_factory.mktemp('hybrid-text') / 'text.db'
    schema = {'integer': 'int64', 'float': 'float64', 'date': 'timestamp'}
    with TextIndex(path, cache_bytes=2*1024**2, readers=1, ordered_fields=schema) as text:
        def rows():
            for i in range(1536):
                meta = {}
                for name in schema:
                    field = range_columns[0][name]
                    if field['valid'][i]:
                        meta[name] = field['values'][i].item()
                category = int(range_columns[2][i])
                if category != 0xffffffff:
                    meta['group'] = 'group' + str(category)
                yield i, ('keyword ' * (1+i%13)) + 'other ' * (i%7) + ('special' if i==1500 else ''), meta
        text.upsert_batch(rows())
    return path


def cascade(built, source, range_columns, text):
    columns = {name: (range_columns[0][name]['path'], kind) for name, kind in text.ordered_fields.items()}
    columns['group'] = (range_columns[1], 'category')
    return StaticCascadeQuery(built[1]._name, built[0], source[3],
        expected_documents=1536, expected_text_generation=text.stats()['generation'],
        columns=columns, category_maps={'group': {'group'+str(i): i for i in range(5)}},
        pages=range_columns[3], probes=9, pool=8192, rerank=1536)


@pytest.mark.parametrize('where', [None, {'group': {'in': ['group1', 'group3']}},
    {'integer': {'gte': 100, 'lt': 500}, 'group': 'group1'},
    {'date': {'gt': 9_025_257_600_123_457}, 'float': {'lt': 20}},
    {'integer': {'gte': 300, 'lt': 200}}, {'group': 'unknown'}])
def test_fusion_uses_two_complete_bounded_prefiltered_lists(built, source, range_columns, text_corpus, where):
    with TextIndex(text_corpus, cache_bytes=2*1024**2, readers=1) as text, cascade(built, source, range_columns, text) as vector:
        q = source[4][3]
        lexical, _, _ = text.search('keyword', top_k=100, where=where, backend='fts5')
        dense, _, _ = vector.search(q, top_k=100, where=where)
        expected = reciprocal_rank_fusion((lexical, dense), top_k=10)
        ids, scores, stats = text.hybrid_search(vector, q, 'keyword', top_k=10,
                                                rank_window=100, where=where)
        assert ids == expected[0] and scores == expected[1]
        assert stats['lexical_candidates'] == len(lexical)
        assert stats['vector_candidates'] == len(dense)
        if where is None:
            assert len(dense) == 100 and len(lexical) == 100
        if isinstance(where, dict) and 'integer' in where:
            eligible = range_columns[0]['integer']
            for doc in ids:
                assert eligible['valid'][doc]
                assert eligible['values'][doc] >= where['integer']['gte']
                assert eligible['values'][doc] < where['integer']['lt']


def test_lexical_branch_contributes_a_document_absent_from_vector_window(built, source, range_columns, text_corpus):
    with TextIndex(text_corpus, cache_bytes=2*1024**2, readers=1) as text, cascade(built, source, range_columns, text) as vector:
        for q in source[4]:
            dense = vector.search(q, top_k=100)[0]
            if 1500 not in dense:
                break
        else:
            pytest.fail('Fixture requires a lexical-only candidate')
        ids, _, stats = text.hybrid_search(vector, q, 'special', rank_window=100)
        assert 1500 in ids
        assert stats['lexical_candidates'] == 1 and stats['vector_candidates'] == 100


def test_changed_text_generation_fails_before_vector_search(built, source, range_columns, text_corpus, monkeypatch):
    with TextIndex(text_corpus, cache_bytes=2*1024**2, readers=1) as text, cascade(built, source, range_columns, text) as vector:
        vector.expected_text_generation -= 1
        monkeypatch.setattr(vector, 'search', lambda *a, **k: pytest.fail('Vector search must not run on mismatched generation'))
        with pytest.raises(RuntimeError, match='generation|snapshot|Generation'):
            text.hybrid_search(vector, source[4][0], 'keyword')


def test_handle_lifetime_capacity_and_invalid_filters(built, source, range_columns, text_corpus):
    with TextIndex(text_corpus, cache_bytes=2*1024**2, readers=1) as text:
        vector = cascade(built, source, range_columns, text)
        with vector:
            with pytest.raises(ValueError): vector.search(source[4][0], top_k=1537)
            with pytest.raises(ValueError): vector.search(source[4][0], where=[])
            with pytest.raises(ValueError): vector.search(source[4][0], where={'unknown': 1})
            vector._lock.acquire()
            try:
                with pytest.raises(RuntimeError, match='one search'):
                    vector.search(source[4][0])
            finally: vector._lock.release()
        vector.close()
        with pytest.raises(RuntimeError, match='closed'): vector.search(source[4][0])
    with pytest.raises(ValueError, match='size'):
        StaticCascadeQuery(built[1]._name, built[0], source[3], expected_documents=99,
                           expected_text_generation=0)


def test_category_mapping_is_bounded_unambiguous_and_frozen(built, source, range_columns):
    def open_with(mapping):
        return StaticCascadeQuery(built[1]._name, built[0], source[3],
            expected_documents=1536, expected_text_generation=0,
            columns={'group': (range_columns[1], 'category')}, category_maps={'group': mapping})
    with pytest.raises(ValueError, match='one-to-one'): open_with({'a': 0, 'b': 0})
    with pytest.raises(ValueError, match='cardinality'): open_with({'a': 5})
    partial = {'a': 0}
    with open_with(partial) as vector:
        partial['a'] = 4
        assert vector._where({'group': 'a'}) == {'group': {'in': [0]}}
        with pytest.raises(ValueError, match='complete'):
            vector._where({'group': {'exists': True}})
        with pytest.raises(ValueError): vector._where({'group': {'exists': 1}})
    with open_with({str(i): i for i in range(5)}) as vector:
        assert vector._where({'group': {'exists': True}}) == {'group': {'in': list(range(5))}}


@pytest.fixture(scope='module')
def native_text_corpus(text_corpus, tmp_path_factory):
    import os
    import sqlite3
    library = os.environ.get('FISSIONDB_TEXT_NATIVE_LIBRARY')
    if not library:
        pytest.skip('Set FISSIONDB_TEXT_NATIVE_LIBRARY to run native hybrid checks')
    path = tmp_path_factory.mktemp('hybrid-native-text') / 'text.db'
    # Keep the shared legacy fixture unchanged; SQLite backup includes its WAL.
    with sqlite3.connect(text_corpus) as source_db, sqlite3.connect(path) as dest_db:
        source_db.backup(dest_db)
    with TextIndex(path, cache_bytes=2*1024**2, readers=1, native_library=library) as text:
        text.rebuild_block_max(block_size=32)
    return path, library


def native_text(native_text_corpus):
    path, library = native_text_corpus
    return TextIndex(path, cache_bytes=2*1024**2, readers=1, native_library=library)


@pytest.mark.parametrize('lexical_window,vector_window', [(20,100), (50,100), (100,100), (200,20), (1600,10)])
@pytest.mark.parametrize('where', [None,
    {'integer': {'gte': 100, 'lt': 500}, 'group': {'in': ['group1', 'group3']}},
    {'integer': {'gte': 300, 'lt': 200}}])
def test_native_asymmetric_windows_are_independent_prefiltered_lists(
        built, source, range_columns, native_text_corpus, lexical_window, vector_window, where):
    with native_text(native_text_corpus) as text, cascade(built, source, range_columns, text) as vector:
        q = source[4][3]
        lexical, _, _ = text.search('keyword', top_k=lexical_window, where=where,
                                    backend='block-max-wand-native')
        dense, _, _ = vector.search(q, top_k=vector_window, where=where)
        expected = reciprocal_rank_fusion((lexical, dense), top_k=10)
        ids, scores, stats = text.hybrid_search(vector, q, 'keyword', rank_window=vector_window,
                                                lexical_window=lexical_window, where=where)
        assert (ids, scores) == expected
        assert stats['text']['backend'] == 'block-max-wand-native'
        assert stats['lexical_window'] == lexical_window
        assert stats['rank_window'] == vector_window
        assert stats['lexical_candidates'] == len(lexical)
        assert stats['vector_candidates'] == len(dense)


def test_native_default_window_preserves_symmetric_results(built, source, range_columns, native_text_corpus):
    with native_text(native_text_corpus) as text, cascade(built, source, range_columns, text) as vector:
        default = text.hybrid_search(vector, source[4][0], 'keyword', rank_window=100)
        explicit = text.hybrid_search(vector, source[4][0], 'keyword', rank_window=100, lexical_window=100)
        assert default[:2] == explicit[:2]
        assert default[2]['lexical_window'] == explicit[2]['lexical_window'] == 100


def test_native_asymmetric_lexical_only_hit_survives_filter(built, source, range_columns, native_text_corpus):
    where = {'integer': {'gte': 700}}
    with native_text(native_text_corpus) as text, cascade(built, source, range_columns, text) as vector:
        for q in source[4]:
            if 1500 not in vector.search(q, top_k=10, where=where)[0]:
                break
        else:
            pytest.fail('Fixture requires a filtered lexical-only candidate')
        ids, _, stats = text.hybrid_search(vector, q, 'special', rank_window=10,
                                           lexical_window=20, where=where)
        assert 1500 in ids
        assert stats['text']['backend'] == 'block-max-wand-native'
        assert stats['lexical_candidates'] == 1


def test_native_asymmetric_window_limits_and_generation_guard(
        built, source, range_columns, native_text_corpus, monkeypatch):
    with native_text(native_text_corpus) as text, cascade(built, source, range_columns, text) as vector:
        monkeypatch.setattr(vector, 'search', lambda *a, **k: pytest.fail('Vector search must not run'))
        for value in (0, 9, 10001, True, 1.5):
            with pytest.raises((ValueError, TypeError)):
                text.hybrid_search(vector, source[4][0], 'keyword', rank_window=100, lexical_window=value)
        vector.expected_text_generation -= 1
        with pytest.raises(RuntimeError, match='generation'):
            text.hybrid_search(vector, source[4][0], 'keyword', rank_window=100, lexical_window=20)
