import pytest

from fissiondb.mapping import IndexMapping
from fissiondb.query import compile_filter, compile_query
from fissiondb.console_discover import intersect_filters, filter_source


@pytest.fixture
def mapping():
    return IndexMapping(3,'filter-test',{'body':'text','category':'keyword','n':'int64',
                                     'date':'timestamp','price':'float64','enabled':'boolean'})


def test_filter_fragment_reuses_query_grammar_and_exact_types(mapping):
    source = 'category IN :categories AND n = :n AND date>=:start AND date<:end'
    params = {'categories':['news','sport'],'n':2**63-1,'start':2**53+1,'end':2**53+2}
    expected = compile_query('FROM "*" SEARCH TEXT(text="a") WHERE '+source, params, mapping=mapping).where
    assert compile_filter(source,params,mapping=mapping) == expected
    assert compile_filter('WHERE '+source,params,mapping=mapping) == expected
    assert compile_filter('  ',mapping=mapping) == {}
    assert compile_filter('EXISTS(n)',mapping=mapping) == {'n':{}}


@pytest.mark.parametrize('source', ['WHERE','n=1 LIMIT 2','n=1 OR n=2','n=1;DELETE x',
    'FROM "*" SEARCH TEXT(text="a")','n=1 AND n=2','n!=1','NOT n=1','__import__("os")',
    'n=9007199254740993e0','body="word"'])
def test_filter_rejects_nonfilter_grammar_and_wrong_types(mapping,source):
    with pytest.raises((ValueError,TypeError)): compile_filter(source,mapping=mapping)


def test_filter_binding_cannot_inject_syntax_and_remains_bounded(mapping):
    payload = 'news" OR n>0'
    assert compile_filter('category=:c',{'c':payload},mapping=mapping)=={'category':{'eq':payload}}
    for params in ({},{'c':'x','unused':1},{'c':None}):
        with pytest.raises((ValueError,TypeError)): compile_filter('category=:c',params,mapping=mapping)
    with pytest.raises(ValueError): compile_filter(' '*(16*1024+1))
    with pytest.raises(ValueError): compile_filter(' AND '.join(f'f{i}=1' for i in range(65)))


def test_chip_and_dsl_intersections_never_replace_an_earlier_predicate(mapping):
    parts = [compile_filter('n>=1 AND n<10 AND category IN ("news","sport")'),
             {'n':{'gte':5}}, {'n':{'lte':8}}, {'category':{'eq':'news'}}]
    assert intersect_filters(parts,mapping)=={'n':{'gte':5,'lte':8},'category':{'in':['news']}}
    assert intersect_filters([{'category':{'eq':'news'}},{'category':{'eq':'sport'}}],mapping)=={
        'category':{'in':[]}}
    assert intersect_filters([{'n':{'eq':2**53+1}},{'n':{'eq':2**53+2}}],mapping)=={
        'n':{'gte':2**53+2,'lte':2**53+1}}
    assert intersect_filters([{'n':{'exists':True}},{'n':{'gt':-1}}],mapping)=={'n':{'gt':-1}}
    assert intersect_filters([{'date':{'gte':'1969-12-31T23:59:59.999999Z'}},
                              {'date':{'gt':-1}}],mapping)=={'date':{'gt':-1}}


@pytest.mark.parametrize('parts',[
    [{'category':{'in':['news','sport']}},{'category':{'eq':'news'}},{'category':{'eq':'news'}}],
    [{'category':{'eq':'news'}},{'category':{'eq':'sport'}}],
    [{'n':{'eq':2**53+1}},{'n':{'eq':2**53+2}}],
    [{'date':{'gte':'1969-12-31T23:59:59.999999Z'}},{'date':{'gte':0,'lt':2**53+1}}],
    [{'n':{'exists':True}},{'category':{'exists':True}}],
])
def test_canonical_filter_handoff_compiles_as_full_query(mapping,parts):
    where=intersect_filters(parts,mapping)
    source=filter_source(where)
    query=compile_query('FROM "*" SEARCH TEXT(text="query") WHERE '+source,mapping=mapping)
    assert query.where==where
