"""Small logical-proof and storage guards; no corpus services or benchmarks."""
from contextlib import closing
import importlib.util
from pathlib import Path
import sqlite3
import sys

import pytest

from fissiondb import TextIndex

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
SPEC = importlib.util.spec_from_file_location('date_index_cost_tested', HERE/'date_index_cost.py')
D = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(D)


@pytest.fixture
def corpus(tmp_path):
    path = tmp_path/'small.db'
    with TextIndex(path, cache_bytes=1024**2, readers=1,
                   ordered_fields={'bench_published_at': 'timestamp'}) as index:
        index.upsert_batch((i, 'common '+('red '*(1+i%5))+('blue' if i%2 else 'green'),
                           {'tag': 'a' if i%2 else 'b', 'bench_published_at': i-32})
                          for i in range(64))
        index.rebuild_block_max(block_size=16)
        yield path, index


def test_logical_proof_covers_all_physical_tables_and_ignores_only_added_index(corpus):
    path, index = corpus
    generation = index.stats()['generation']
    with index._lease() as connection:
        before = D.logical_proof(connection)
        physical = {name for name, sql in connection.execute(
            "SELECT name,sql FROM sqlite_schema WHERE type='table'")
            if not sql or 'CREATE VIRTUAL TABLE' not in sql.upper()}
        assert set(before['tables']) == physical
        assert {'documents', 'config', 'metadata', 'ordered_values', 'bmw_data',
                'bmw_headers', 'bmw_terms', 'postings_data', 'postings_idx',
                'postings_docsize', 'postings_config'} <= physical
    assert index.build_ordered_index() is True
    with index._lease() as connection:
        assert D.logical_proof(connection) == before
    assert index.stats()['generation'] == generation
    assert index.stats()['block_max_wand']


@pytest.mark.parametrize('table,sql,parameters', [
    ('config', "UPDATE config SET value=CAST(value AS INTEGER)+1 WHERE key='generation'", ()),
    ('documents', 'UPDATE documents SET body=? WHERE id=0', ('changed text',)),
    ('metadata', "UPDATE metadata SET key=key||'_changed' WHERE doc_id=0", ()),
    ('ordered_values', 'UPDATE ordered_values SET key=? WHERE doc_id=0', (b'\x80'*8,)),
    ('bmw_terms', 'UPDATE bmw_terms SET df=df+1 WHERE term=?', ('common',)),
    ('bmw_data', 'UPDATE bmw_data SET payload=? WHERE id=(SELECT min(id) FROM bmw_data)', (b'changed',)),
    ('bmw_headers', 'UPDATE bmw_headers SET block_id=block_id+1 WHERE term=?', ('common',)),
    ('postings_data', 'UPDATE postings_data SET block=? WHERE id=(SELECT min(id) FROM postings_data)', (b'changed',)),
])
def test_logical_proof_detects_text_metadata_and_stored_posting_mutations(corpus, table, sql, parameters):
    _, index = corpus
    connection = index._writer
    before = D.logical_proof(connection)
    connection.execute('BEGIN IMMEDIATE')
    try:
        connection.execute(sql, parameters)
        after = D.logical_proof(connection)
        assert after['tables'][table] != before['tables'][table]
    finally:
        connection.execute('ROLLBACK')
    assert D.logical_proof(connection) == before


def test_schema_proof_does_not_ignore_unrelated_changes(corpus):
    _, index = corpus
    connection = index._writer
    before = D.logical_proof(connection)
    connection.execute('CREATE INDEX unrelated_ordered_index ON ordered_values(key)')
    after = D.logical_proof(connection)
    assert after['tables'] == before['tables']
    assert after['schema'] != before['schema']


def test_index_storage_counts_pages_independently_from_file_growth(corpus):
    path, index = corpus
    with index._lease() as connection:
        before = D.disk(connection, path)
        assert before['index'] == dict(pages=0, bytes=0, payload_bytes=0)
    index.build_ordered_index()
    with index._lease() as connection:
        after = D.disk(connection, path)
        assert after['index']['pages'] > 0
        assert after['index']['bytes'] == after['index']['pages']*after['page_size']
        assert 0 < after['index']['payload_bytes'] < after['index']['bytes']
        assert after['freelist_count'] >= 0
        assert str(path) in after['files']


def test_write_input_stream_preserves_real_text_and_uses_stable_fresh_ids(corpus):
    path, index = corpus
    with index._lease() as connection:
        originals = list(connection.execute('SELECT body FROM documents ORDER BY id LIMIT 5'))
    rows = list(D.documents(path, 5))
    assert [row[0] for row in rows] == list(range(1_000_000, 1_000_005))
    assert [row[1] for row in rows] == [row[0] for row in originals]
    for ordinal, (_, _, metadata) in enumerate(rows):
        assert metadata == dict(bench_group2='g'+str(ordinal%2),
                                bench_group100='g'+str(ordinal%100),
                                bench_published_at=1_577_836_800_000_000+
                                    (ordinal*7919%1_000_000)*60_000_000)
    with closing(D.connect(path)) as connection:
        with pytest.raises(sqlite3.OperationalError, match='readonly'):
            connection.execute("UPDATE documents SET body='changed'")
