"""Native BMW exactness, snapshots, bounded protocol and failure handling."""
import json
import os
from pathlib import Path
import random
import sqlite3
import struct
import subprocess
import threading

import pytest

from fissiondb import TextIndex
from fissiondb import _text_bmw as reference
from fissiondb import _text_bmw_native as native
from fissiondb.text import _match

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope='session')
def native_library(tmp_path_factory):
    configured = os.environ.get('FISSIONDB_TEXT_NATIVE_LIBRARY')
    if configured:
        path = Path(configured).resolve(strict=True)
    else:
        path = tmp_path_factory.mktemp('bmw-native-build') / 'fission_bmw_native.so'
        command = ['cc', '-O3', '-std=c11', '-Wall', '-Wextra', '-Werror',
                   '-Wno-misleading-indentation', '-ffp-contract=off', '-shared', '-fPIC']
        if os.environ.get('FISSIONDB_SQLITE_INCLUDE'):
            command += ['-I', os.environ['FISSIONDB_SQLITE_INCLUDE']]
        command += [str(ROOT/'src/text_bmw_native.c'), '-o', str(path), '-lm']
        subprocess.run(command, check=True, capture_output=True, text=True)
    return path


def open_text(path, library, **kwargs):
    return TextIndex(path, cache_bytes=2*1024**2, readers=2,
                     native_library=library, **kwargs)


def compare(t, query, *, top_k=10, where=None, mode='any'):
    with t._lease() as c:
        expression = _match(query, mode)
        suffix, params = t._where(where)
        snapshot = reference.state(c)
        python = reference.search(c, expression, mode, top_k, suffix, params, snapshot)
        compiled = native.search(c, expression, mode, top_k, suffix, params, snapshot)
        canonical = t._search(c, query, top_k, where, mode, backend='fts5')
    assert compiled is not None
    assert compiled[:2] == python[:2] == canonical[:2]
    return compiled, python


@pytest.fixture
def corpus(tmp_path, native_library):
    rng = random.Random(71982)
    with open_text(tmp_path/'text.db', native_library) as t:
        t.upsert_batch((i*7, ' '.join(['common', 'café' if i%5 else 'résumé'] +
                          rng.choices(['red','green','blue','yellow','black','white','alpha'],
                                      k=1+(i*17)%90) + ['rare']*(i%3 if i%23==0 else 0)),
                        {'group': i%11, 'year': 1980+i%37}) for i in range(521))
        t.rebuild_block_max(block_size=32)
        yield t


@pytest.mark.parametrize('mode', ['any', 'all'])
@pytest.mark.parametrize('top_k', [1, 10, 100, 1000])
def test_native_exact_scores_ids_against_python_and_fts(corpus, mode, top_k):
    for query in ('common', 'red green', 'RARE rare Café cafe', 'missing red',
                  'missing', '', 'résumé blue alpha'):
        compare(corpus, query, top_k=top_k, mode=mode)


@pytest.mark.parametrize('where', [{'group': 4}, {'group': [1, 4, 7]},
    {'year': ('range', 1984, 2010)}, {'group': 2, 'year': ('range', 1987, 2004)},
    {'group': []}, {'absent': ('exists',)}])
def test_native_filters_before_topk(corpus, where):
    for query in ('common', 'red green rare', 'RARE rare Café cafe'):
        compiled, python = compare(corpus, query, where=where, top_k=37)
        # Same block choices, phrase order, filter LRU, and scoring budget.
        assert compiled[2] == python[2]


def test_random_queries_and_64_terms(corpus):
    rng = random.Random(8110)
    terms = ['red','green','blue','alpha','common','rare','cafe','absent']
    for _ in range(60):
        query = ' '.join(rng.choices(terms, k=rng.randint(1, 7)))
        compare(corpus, query, top_k=rng.choice([1, 10, 50]),
                mode=rng.choice(['any', 'all']), where={'group': rng.randrange(11)})
    compare(corpus, ' '.join(['red'] + ['absent'+str(i) for i in range(63)]))


def test_filter_lru_eviction_beyond_1024_ids(tmp_path, native_library):
    with open_text(tmp_path/'lru.db', native_library) as t:
        t.upsert_batch((i*3, 'common '+('alpha '*(i%5+1))+
                        ('beta ' if i%3 else '')+('filler '*(i%17)),
                        {'group': i%11, 'year': 1980+i%37}) for i in range(4301))
        t.rebuild_block_max(block_size=64)
        for query in ('common', 'alpha beta common', 'beta common'):
            compiled,python=compare(t,query,top_k=1000,where={'group':9})
            assert compiled==python
            # Fewer than top_k eligible hits means the entire common list is
            # traversed, forcing multiple rotations through the 1024-ID LRU.
            assert compiled[2]['filter_blocks']>1024//64
            assert len(compiled[0])<1000


def test_native_configured_backend_is_explicit(corpus):
    result = corpus.search('red green', backend='block-max-wand-native')
    assert result[2]['backend'] == 'block-max-wand-native'
    assert corpus.search('red green')[2]['backend'] == 'block-max-wand-native'


def test_empty_index_and_sparse_boundary_ids(tmp_path, native_library):
    with open_text(tmp_path/'text.db', native_library) as t:
        t.rebuild_block_max(block_size=16)
        assert compare(t, 'word')[0][0] == []
        t.upsert_batch([(0, 'word', {}), (2**32-2, 'word word', {})])
        assert compare(t, 'word', top_k=10)[0][0] == [2**32-2, 0]
        t.delete(0); t.delete(2**32-2)
        assert compare(t, 'word')[0][0] == []


def test_documents_with_no_tokenizer_terms(tmp_path, native_library):
    with open_text(tmp_path/'empty-texts.db', native_library) as t:
        t.upsert_batch((i, ['', '!!!', '...', '---', ',,,'][i%5], {})
                       for i in range(10))
        t.rebuild_block_max(block_size=16)
        with t._lease() as c:
            snapshot=reference.state(c)
            assert snapshot['documents']==10 and snapshot['tokens']==0
            assert snapshot['avgdl']==0
        for query in ('anything', '!!', 'two absent'):
            assert compare(t, query)[0][0] == []
        # A later real token changes avgdl and must immediately become visible.
        t.upsert(10, 'anything', {})
        assert compare(t, 'anything')[0][0] == [10]
        t.delete(10)
        assert compare(t, 'anything')[0][0] == []


def test_zero_mean_with_positive_postings_is_rejected(corpus):
    with corpus._lease(True) as c:
        snapshot=reference.state(c);snapshot['avgdl']=0
        reference._save(c,snapshot)
    with pytest.raises(sqlite3.OperationalError, match='term statistics'):
        corpus.search('red',backend='block-max-wand-native')


@pytest.mark.parametrize('denominator,accumulator', [(False, False), (False, True), (True, False), (True, True)])
def test_each_arithmetic_profile_matches_python(corpus, monkeypatch, denominator, accumulator):
    with corpus._lease(True) as c:
        snapshot = reference.state(c)
        arithmetic = dict(snapshot['arithmetic'], denominator_fma=denominator,
                          accumulator_fma=accumulator)
        snapshot['arithmetic'] = arithmetic
        reference._save(c, snapshot)
    monkeypatch.setattr(reference, '_profile', lambda c: arithmetic)
    with corpus._lease() as c:
        for query in ('red blue common', 'Rare rare CAFÉ café', 'green black yellow'):
            expression = _match(query, 'any'); snapshot = reference.state(c)
            a = reference.search(c, expression, 'any', 100, '', [], snapshot)
            b = native.search(c, expression, 'any', 100, '', [], snapshot)
            assert a == b


def test_live_edits_deletions_and_reopen(tmp_path, native_library):
    path = tmp_path/'live.db'
    with open_text(path, native_library) as t:
        t.rebuild_block_max(block_size=16)
        for start in range(0, 200, 25):
            t.upsert_batch((i, 'red '*((i%7)+1)+'common', {'group': i%3}) for i in range(start, start+25))
            compare(t, 'red common', where={'group': 2}, top_k=30)
        t.upsert_batch([(3,'blue blue',{'group':2}), (3,'red blue blue',{'group':1}),
                        (199,'blue',{'group':2}), (5000,'red '*40,{'group':2})])
        for i in (0, 3, 44, 199): t.delete(i)
        compare(t, 'red blue common', top_k=100)
        compare(t, 'red blue common', top_k=100, where={'group': 2})
    with open_text(path, native_library) as t:
        compare(t, 'red blue common', top_k=100)


def test_wal_snapshot_is_same_connection(corpus):
    with corpus._lease() as c:
        snapshot = reference.state(c)
        expression = _match('novel', 'any')
        assert native.search(c, expression, 'any', 10, '', [], snapshot)[0] == []
        error = []
        def mutate():
            try: corpus.upsert(100000, 'novel novel novel', {'group':2})
            except BaseException as exc: error.append(exc)
        worker = threading.Thread(target=mutate); worker.start(); worker.join(timeout=10)
        assert not worker.is_alive() and not error
        # Publication on the writer must not change this reader's snapshot.
        assert native.search(c, expression, 'any', 10, '', [], snapshot)[0] == []
    assert corpus.search('novel', backend='block-max-wand-native')[0] == [100000]


def test_stale_projection_and_missing_library_fail_explicitly(corpus, tmp_path):
    with corpus._lease() as c:
        snapshot = reference.state(c); snapshot['generation'] -= 1
        with pytest.raises(reference.ProjectionUnavailable, match='stale'):
            native.search(c, _match('red','any'), 'any', 10, '', [], snapshot)
        with pytest.raises(FileNotFoundError): native.install(c, tmp_path/'absent.so')
    with pytest.raises(ValueError, match='transaction'):
        native.search(corpus._writer, '"red"', 'any', 10, '', [], reference.state(corpus._writer))


def test_typed_sql_parameters_and_blob_boundaries(corpus):
    suffix = (' AND d.id >= ? AND d.id < ? AND ? = ? AND ? IS NULL '
              'AND CAST(? AS BLOB) < CAST(? AS BLOB) AND ? = ?')
    parameters = [7, 200, 'é', 'é', None, b'\x00\xff', b'\x01\x00', 1.25, 1.25]
    with corpus._lease() as c:
        snapshot = reference.state(c)
        result = native.search(c, '"red"', 'any', 100, suffix, parameters, snapshot)
        expected = c.execute('SELECT rowid,-rank FROM postings WHERE postings MATCH ? AND rowid>=? AND rowid<? ORDER BY rank,rowid LIMIT 100', ('"red"',7,200)).fetchall()
    assert result[:2] == ([r[0] for r in expected],[r[1] for r in expected])


@pytest.mark.parametrize('bad', [b'', b'bad', struct.pack('<I', 0)*12])
def test_corrupt_request_fails(corpus, bad):
    with corpus._lease() as c:
        with pytest.raises(sqlite3.OperationalError):
            c.execute('SELECT fission_bmw_search(?,?,?)',(bad,'',struct.pack('<I',0))).fetchone()


def test_protocol_bounds_and_statement_injection(corpus):
    with corpus._lease() as c:
        snapshot = reference.state(c)
        request = native._request(['red'], 'any', 10, snapshot, snapshot['arithmetic'])
        for parameters in (b'', struct.pack('<I',5000), struct.pack('<III',1,999,0)):
            with pytest.raises(sqlite3.OperationalError):
                c.execute('SELECT fission_bmw_search(?,?,?)',(request,'',parameters)).fetchone()
        with pytest.raises(sqlite3.OperationalError):
            native.search(c,'"red"','any',10,' AND 1; DROP TABLE documents',[],snapshot)
        with pytest.raises(sqlite3.OperationalError):
            native.search(c,'"red"','any',10,' AND d.id=?',[],snapshot)
        assert c.execute('SELECT count(*) FROM documents').fetchone()[0] == 521
        with pytest.raises(ValueError): native._parameters([float('nan')])
        with pytest.raises(ValueError): native._parameters([2**63])
        with pytest.raises(ValueError): native._parameters([b'x'*(native.MAX_INPUT+1)])


@pytest.mark.parametrize('damage', ['payload','header','missing','oversize_tail'])
def test_corrupt_projection_errors_not_silent_results(tmp_path, native_library, damage):
    with open_text(tmp_path/'corrupt.db', native_library) as t:
        t.upsert_batch((i,'common',{}) for i in range(35))
        t.rebuild_block_max(block_size=16)
        with t._lease(True) as c:
            if damage=='payload':
                c.execute('UPDATE bmw_data SET payload=x\'80\' WHERE id=(SELECT block_id FROM bmw_headers WHERE term=\'common\' ORDER BY last_id LIMIT 1)')
            elif damage=='header':
                c.execute('UPDATE bmw_headers SET count=0 WHERE term=\'common\'')
            elif damage=='missing':
                c.execute('DELETE FROM bmw_data WHERE id=(SELECT block_id FROM bmw_headers WHERE term=\'common\' ORDER BY last_id LIMIT 1)')
            else:
                c.execute('UPDATE bmw_tails SET payload=zeroblob(40000) WHERE term=\'common\'')
        with pytest.raises(sqlite3.OperationalError):
            t.search('common',top_k=100,backend='block-max-wand-native')


def test_block_bounds_and_ties_skip_payloads(tmp_path, native_library):
    with open_text(tmp_path/'bounds.db', native_library) as t:
        t.upsert_batch((i, 'common '+('filler '*100 if 16<=i<1984 else ''), {}) for i in range(2000))
        t.rebuild_block_max(block_size=16)
        compiled,python=compare(t,'common',top_k=10)
        assert compiled==python
        assert compiled[2]['blocks_decoded'] < 10
        assert compiled[2]['blocks_pruned'] > 100


def test_format_three_reader(tmp_path, native_library):
    with open_text(tmp_path/'v3.db', native_library) as t:
        t.upsert_batch((i,'red '*((i%4)+1)+'blue',{}) for i in range(100))
        t.rebuild_block_max(block_size=16)
        with t._lease(True) as c:
            for term,payload,count in c.execute('SELECT term,payload,count FROM bmw_tails').fetchall():
                docs,tfs,lengths=reference._unpack(payload,count)
                reference._insert_block(c,term,list(zip(docs,tfs,lengths)))
            c.execute('DROP TABLE bmw_tails')
            state=reference.state(c);state['format']=3;reference._save(c,state)
        compare(t,'red blue',top_k=100)
