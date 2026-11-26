import datetime as dt
import json
import math
from pathlib import Path

import numpy as np
import pytest

from fissiondb.mapping import FieldSpec, IndexMapping, validate_index_pattern
from fissiondb.text import TextIndex


def mapping(**kw):
    return IndexMapping(3, 'test-embedding-v1', {
        'body': {'type': 'text', 'required': True}, 'language': 'keyword',
        'tags': {'type': 'keyword', 'multi': True}, 'year': 'int64',
        'price': 'float64', 'published': 'timestamp', 'enabled': 'boolean',
    }, **kw)


def test_canonical_documents_and_exact_ordered_values():
    m = mapping()
    text, meta = m.prepare_document({'body': 'hello', 'language': 'fr',
        'tags': ['one', 'two', 'one'], 'year': 2**53 + 1,
        'price': -0.0, 'published': '1969-12-31T23:59:59.999999Z', 'enabled': False})
    assert text == 'hello'
    assert meta == {'language': 'fr', 'tags': ['one', 'two'], 'year': 2**53+1,
                    'price': 0.0, 'published': -1, 'enabled': False}
    assert m.ordered_fields == {'year': 'int64', 'price': 'float64', 'published': 'timestamp'}
    assert m.validate_document({'body': '', 'tags': [], 'language': None}) == {'body': ''}
    with pytest.raises(ValueError, match='required'):
        m.validate_document({'body': None})
    with pytest.raises(ValueError, match='Unknown'):
        m.validate_document({'body': '', 'surprise': 1})


@pytest.mark.parametrize('field,value', [
    ('year', True), ('year', 1.1), ('year', '2'), ('year', 2**63),
    ('price', '1.1'), ('price', True), ('price', 2**53+1), ('price', math.nan),
    ('published', '2026-01-01'), ('published', '2026-01-01T00:00:00'),
    ('published', '2026-01-01T00:00:00.1234567Z'), ('published', 0.0),
    ('enabled', 'false'), ('enabled', 1), ('language', 1),
    ('language', ['fr']), ('tags', 'fr'), ('tags', [None]), ('tags', ['x']*257),
    ('body', {'text': 'nested'}), ('language', 'x\x01y'),
])
def test_strict_types_without_coercion(field, value):
    with pytest.raises((TypeError, ValueError)):
        mapping().validate_document({'body': 'text', field: value})


def test_mapping_roundtrip_create_only_and_duplicate_json(tmp_path):
    m = mapping()
    target = tmp_path/'new'/'mapping.json'
    assert m.save(target)
    assert not m.save(target)
    loaded = IndexMapping.load(target)
    assert loaded.to_dict() == m.to_dict()
    assert not list(target.parent.glob('.mapping.json.*'))
    with pytest.raises(ValueError, match='different'):
        IndexMapping(2, 'other').save(target)
    assert IndexMapping.load(target).to_dict() == m.to_dict()
    assert not list(target.parent.glob('.mapping.json.*'))
    target.write_text('{"version":1,"version":1,"vector":{"dimensions":3,"model":"m"}}')
    with pytest.raises(ValueError, match='Duplicate'):
        IndexMapping.load(target)


@pytest.mark.parametrize('change', [
    {'version': 2}, {'version': True}, {'unknown': 1},
    {'vector': {'dimensions': 0, 'model': 'm'}},
    {'vector': {'dimensions': 1025, 'model': 'm'}},
    {'vector': {'dimensions': True, 'model': 'm'}},
    {'vector': {'dimensions': 3, 'model': ''}},
    {'vector': {'dimensions': 3, 'model': 'm', 'metric': 'l2'}},
    {'vector': {'dimensions': 3, 'model': 'm', 'unknown': 1}},
    {'fields': {'x': 'unknown'}}, {'fields': {'x': {'type': 'int64', 'multi': True}}},
    {'fields': {'x': {'type': 'text', 'required': 1}}},
    {'fields': {'x': {'type': 'text', 'extra': False}}}, {'fields': {'bad.name': 'keyword'}},
])
def test_schema_rejects_unknown_or_unimplemented_contracts(change):
    value = mapping().to_dict()
    value.update(change)
    with pytest.raises((ValueError, TypeError)):
        IndexMapping.from_dict(value)


def test_vector_float32_boundary_and_contract():
    m = mapping()
    assert m.validate_vector([1, 2, 3]) == (1.0, 2.0, 3.0)
    assert m.validate_vector(np.array([1, 2, 3], dtype='f8')) == (1.,2.,3.)
    for vector in ([1,2], [0,0,0], [True,1,2], ['1','2','3'], [1,float('inf'),2],
                   [1,1e40,2], [[1],[2],[3]], 'abc', [1e-100,0,0]):
        with pytest.raises((ValueError, TypeError)):
            m.validate_vector(vector)
    m.assert_compatible(mapping(), mode='hybrid', fields=['year'])
    with pytest.raises(ValueError, match='embedding'):
        m.assert_compatible(IndexMapping(3, 'different-model', m.fields))
    with pytest.raises(ValueError, match='field'):
        m.assert_compatible(IndexMapping(3, m.model, {'year':'float64'}), fields=['year'])
    # Text-only comparisons do not need a common embedding model.
    m.assert_compatible(IndexMapping(2, 'different-model', m.fields), mode='text')


def test_filters_are_executable_with_exact_text_backend(tmp_path):
    m = mapping()
    with TextIndex(tmp_path/'text.db', ordered_fields=m.ordered_fields,
                   cache_bytes=1024**2, readers=1) as text:
        rows = [
            {'body':'hello', 'language':'fr', 'year':2**53+1, 'published':-1, 'enabled':True},
            {'body':'hello', 'language':'en', 'year':2**53+2, 'published':0, 'enabled':False},
            {'body':'hello', 'language':'fr', 'year':None, 'published':1},
        ]
        for i, doc in enumerate(rows):
            body, meta = m.prepare_document(doc)
            text.upsert(i, body, meta)
        cases = [({'year': {'gte':2**53+1, 'lt':2**53+2}}, [0]),
                 ({'published': {'lt':0}}, [0]),
                 ({'enabled': {'in':[False]}}, [1]),
                 ({'year': {'exists':True}}, [0,1]),
                 ({'language': ['fr']}, [0,2]),
                 ({'year': {'gt':2**53+2, 'lt':2**53+1}}, [])]
        for where, expected in cases:
            ids, _, _ = text.search('hello', where=m.validate_where(where), top_k=10)
            assert sorted(ids) == expected


@pytest.mark.parametrize('where', [
    {'bad':'x'}, {'body':'hello'}, {'year': {'in':[1,2]}}, {'year': {'eq':True}},
    {'enabled': {'eq':0}}, {'language': {'lt':'z'}}, {'language': {}},
    {'language': {'eq':'fr','in':['en']}}, {'year': {'exists':False}},
    {'year': {'exists':True,'gte':1}}, {'year': {'eq':1,'==':1}},
    {'published': {'gte':'2026-01-01'}},
])
def test_filter_errors_are_explicit(where):
    with pytest.raises((ValueError, TypeError)):
        mapping().validate_where(where)


def test_mapping_immutable_and_limits(tmp_path):
    m = mapping()
    with pytest.raises(TypeError):
        m.fields['x'] = FieldSpec('int64')
    with pytest.raises(ValueError):
        IndexMapping(3, 'm', {f'f{i}':'keyword' for i in range(33)})
    with pytest.raises(ValueError):
        m.validate_document({'body': 'x' * (1024**2)})
    oversized = tmp_path/'oversized.json'
    oversized.write_bytes(b' ' * (64*1024+1))
    with pytest.raises(ValueError):
        IndexMapping.load(oversized)
    assert validate_index_pattern('articles-202?-*') == 'articles-202?-*'
    assert validate_index_pattern('Qdrant · 10M') == 'Qdrant · 10M'
    for pattern in ('', '../*', 'a\\b', 'a[bc]', 'a\tb', 'a\nb', 'a\x7fb', 'x'*257):
        with pytest.raises(ValueError):
            validate_index_pattern(pattern)


def test_concurrent_same_mapping_creation_is_idempotent(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    m = mapping()
    target = tmp_path/'mapping.json'
    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(lambda _: m.save(target), range(4)))
    assert outcomes.count(True) == 1
    assert IndexMapping.load(target).to_dict() == m.to_dict()
    assert not list(tmp_path.glob('.mapping.json.*'))


def test_stable_text_field_order_after_reopen(tmp_path):
    m = IndexMapping(3, 'm', {'z':'text','a':'text','cat':'keyword'})
    m.save(tmp_path/'mapping.json')
    document = {'z':'last','a':'first','cat':'news'}
    assert m.prepare_document(document) == IndexMapping.load(tmp_path/'mapping.json').prepare_document(document)
    assert m.prepare_document(document) == ('first\nlast', {'cat':'news'})
