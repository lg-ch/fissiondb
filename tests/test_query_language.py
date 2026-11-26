import math

import pytest

from fissiondb.mapping import IndexMapping
from fissiondb.query import QuerySyntaxError, SearchQuery, compile_query
from fissiondb.text import TextIndex


@pytest.fixture
def mapping():
    return IndexMapping(3, 'm', {'body':'text','lang':'keyword','year':'int64',
                                'date':'timestamp','enabled':'boolean'})


def test_hybrid_compiles_to_canonical_json(mapping):
    q = compile_query('FROM "articles-*" SEARCH HYBRID(text=:q, vector=:v) '
        'WHERE lang IN ("fr", "en") AND date >= :since AND date < :until '
        'AND enabled = true LIMIT :k',
        {'q':'hello " OR invented operator', 'v':[1,2,3],
         'since':'1969-12-31T23:59:59.999999Z', 'until':1, 'k':15}, mapping=mapping)
    assert q.to_dict() == {'index_pattern':'articles-*', 'mode':'hybrid',
        'text':'hello " OR invented operator', 'vector':[1.,2.,3.], 'top_k':15,
        'where':{'lang':{'in':['fr','en']}, 'date':{'gte':-1,'lt':1}, 'enabled':{'eq':True}}}
    assert SearchQuery.from_dict(q.to_dict(), mapping=mapping).to_dict() == q.to_dict()


def test_case_quotes_literals_exact_integer_and_defaults(mapping):
    q = compile_query("from 'news-*' search text(text='l''index') "
                      "where year = 9007199254740993", mapping=mapping)
    assert q.text == "l'index"
    assert q.top_k == 10
    assert q.where == {'year':{'eq':2**53+1}}
    assert compile_query('FROM "x" SEARCH VECTOR(vector=:v)', {'v':[1,2,3]}, mapping=mapping).text is None


def test_unbound_query_revalidates_each_target(mapping):
    q = compile_query('FROM "x*" SEARCH VECTOR(vector=:v) WHERE year > 1', {'v':[1,2,3]})
    assert q.validated(mapping).where == {'year':{'gt':1}}
    with pytest.raises(ValueError, match='components'):
        q.validated(IndexMapping(4,'m',{'year':'int64'}))
    with pytest.raises(ValueError, match='category predicate'):
        q.validated(IndexMapping(3,'m',{'year':'keyword'}))
    # An unbound query may be syntactically valid but have incompatible types.
    q = compile_query('FROM "x" SEARCH TEXT(text="hi") WHERE year = "12"')
    with pytest.raises(TypeError):
        q.validated(mapping)


def test_dsl_exists_and_ranges_reach_real_backend(tmp_path, mapping):
    with TextIndex(tmp_path/'text.db', ordered_fields=mapping.ordered_fields,
                   cache_bytes=1024**2, readers=1) as text:
        for i, doc in enumerate([{'body':'hello','year':1,'date':-1},
                                 {'body':'hello','year':2,'date':1},
                                 {'body':'hello','date':2}]):
            body, meta = mapping.prepare_document(doc)
            text.upsert(i,body,meta)
        q = compile_query('FROM "x" SEARCH TEXT(text="hello") WHERE EXISTS(year) AND date < 0', mapping=mapping)
        ids, _, _ = text.search(q.text, where=q.where, top_k=q.top_k)
        assert ids == [0]
        assert compile_query('FROM "x" SEARCH TEXT(text="hello") WHERE lang IN ()', mapping=mapping).where == {'lang': {'in':[]}}


@pytest.mark.parametrize('source', [
    'SELECT * FROM x', 'FROM "x" DELETE ALL',
    'FROM "x" SEARCH UNKNOWN(text="a")', 'FROM "x" SEARCH TEXT()',
    'FROM "x" SEARCH TEXT(text="a", text="b")',
    'FROM "x" SEARCH VECTOR(text="a")',
    'FROM "x" SEARCH TEXT(text="a",vector=:v)',
    'FROM "x" SEARCH TEXT(text="a"); DROP TABLE documents',
    'FROM "x" SEARCH TEXT(text="a") WHERE year != 1',
    'FROM "x" SEARCH TEXT(text="a") WHERE year <> 1',
    'FROM "x" SEARCH TEXT(text="a") WHERE year = 1 OR year = 2',
    'FROM "x" SEARCH TEXT(text="a") WHERE NOT year = 1',
    'FROM "x" SEARCH TEXT(text="a") WHERE year = 1 AND year = 2',
    'FROM "x" SEARCH TEXT(text="a") WHERE year = null',
    'FROM "x" SEARCH TEXT(text="a") WHERE year = 1 LIMIT 3 LIMIT 4',
    'FROM "x" SEARCH TEXT(text="a") LIMIT true',
    'FROM "x" SEARCH TEXT(text="a") LIMIT 1.5',
    'FROM "x" SEARCH TEXT(text="a") LIMIT 10001',
    'FROM "x" SEARCH TEXT(text="a") WHERE year = 1e1000',
    'FROM "x" SEARCH TEXT(text="a") WHERE year = 9223372036854775808',
    'FROM "x" SEARCH TEXT(text="a") WHERE year = 01',
    'FROM "x" SEARCH TEXT(text="a") WHERE year = 1 -- comment',
    'FROM "x" SEARCH TEXT(text="a") WHERE __import__("os") = 1',
    'FROM "../*" SEARCH TEXT(text="a")',
])
def test_unsupported_and_ambiguous_queries_fail(source):
    with pytest.raises((ValueError, TypeError)):
        compile_query(source)


def test_binding_injection_and_parameter_errors(mapping):
    payload = 'fr" OR year > 0; DELETE EVERYTHING'
    q = compile_query('FROM "x" SEARCH TEXT(text=:q) WHERE lang = :lang',
                      {'q':'hello', 'lang':payload}, mapping=mapping)
    assert q.where == {'lang':{'eq':payload}}
    for params in ({}, {'q':'a','unused':1}, {'q':None}, {'q':['a']}, {'q':'a\0b'}):
        with pytest.raises((ValueError,TypeError)):
            compile_query('FROM "x" SEARCH TEXT(text=:q)', params, mapping=mapping)
    with pytest.raises(QuerySyntaxError) as error:
        compile_query('FROM "x" SEARCH TEXT(text=:missing)')
    assert error.value.position == 26


def test_scalar_and_vector_resource_limits(mapping):
    for vector in ([1,2], [True,1,2], [0,0,0], [1,math.nan,2], ['1','2','3']):
        with pytest.raises((ValueError,TypeError)):
            compile_query('FROM "x" SEARCH VECTOR(vector=:v)', {'v':vector}, mapping=mapping)
    with pytest.raises(ValueError):
        compile_query(' '*(16*1024+1))
    values = ','.join('"x"' for _ in range(257))
    with pytest.raises(ValueError):
        compile_query('FROM "x" SEARCH TEXT(text="a") WHERE lang IN ('+values+')')
    conditions = ' AND '.join(f'f{i}=1' for i in range(65))
    with pytest.raises(ValueError):
        compile_query('FROM "x" SEARCH TEXT(text="a") WHERE '+conditions)
    with pytest.raises(ValueError):
        compile_query('FROM "x" SEARCH TEXT(text="a")', {f'p{i}':1 for i in range(65)})


def test_json_interface_is_not_a_filter_bypass(mapping):
    q = compile_query('FROM "x" SEARCH TEXT(text="hello")')
    data = q.to_dict()
    for patch in ({'mode':'script'}, {'top_k':True}, {'text':None}, {'vector':[1,2,3]},
                  {'where':{'year':{'sql':'DROP TABLE x'}}}, {'extra':1}):
        with pytest.raises((ValueError,TypeError)):
            SearchQuery.from_dict(dict(data, **patch), mapping=mapping)
    with pytest.raises(ValueError):
        SearchQuery('x','unknown','hello',None,{},10).validated(mapping)
    with pytest.raises(ValueError, match='mapped text'):
        q.validated(IndexMapping(3,'m',{'lang':'keyword'}))
    data['where']['x'] = 1
    assert q.where == {}


def test_in_parameter_and_exists_named_field(mapping):
    q = compile_query('FROM "x" SEARCH TEXT(text="hello") WHERE lang IN :languages',
                      {'languages':['fr','en']}, mapping=mapping)
    assert q.where == {'lang':{'in':['fr','en']}}
    for bad in ('fr', [None], ['fr']*257):
        with pytest.raises((TypeError,ValueError)):
            compile_query('FROM "x" SEARCH TEXT(text="hello") WHERE lang IN :languages',
                          {'languages':bad}, mapping=mapping)
    m = IndexMapping(3,'m',{'body':'text','EXISTS':'int64'})
    q = compile_query('FROM "x" SEARCH TEXT(text="hello") WHERE EXISTS = 1', mapping=m)
    assert q.where == {'EXISTS':{'eq':1}}
