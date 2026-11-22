"""Native allowed sets: exact membership, bounded overflow, framing and snapshots."""
import os
from pathlib import Path
import sqlite3
import struct
import subprocess
import threading

import pytest

from fissiondb import _text_bmw as reference
from fissiondb import _text_bmw_native as native
from test_text_bmw_native import ROOT, native_library, open_text


LIMIT = 32 * 1024**2
NAMES = native.STAT_NAMES + ('filter_prepare_rows', 'filter_prepare_bytes',
                            'filter_mode', 'filter_prepare_us', 'filter_checks')


def run(c, suffix, params, plan=None, *, term='common', mode='any', top_k=100):
    snapshot = reference.state(c)
    phrases = term if isinstance(term, list) else [term]
    request = native._request(phrases, mode, top_k, snapshot, snapshot['arithmetic'])
    arguments = (request, suffix, native._parameters(params))
    if plan is None:
        blob = c.execute('SELECT fission_bmw_search(?,?,?)', arguments).fetchone()[0]
        names, magic = native.STAT_NAMES, 0x314F4D42
    else:
        blob = c.execute('SELECT fission_bmw_search(?,?,?,?)', (*arguments, plan)).fetchone()[0]
        names, magic = NAMES, 0x324F4D42
    found, count = struct.unpack_from('<II', blob)
    assert found == magic
    head = 8 + len(names) * 8
    assert len(blob) == head + 12 * count
    hits = [struct.unpack_from('<Id', blob, head + i * 12) for i in range(count)]
    counters = dict(zip(names, struct.unpack_from('<' + 'Q' * len(names), blob, 8)))
    return hits, counters


def grouped(*statements):
    result = bytearray(struct.pack('<I', len(statements)))
    for sql in statements:
        raw = sql.encode()
        result += struct.pack('<I', len(raw)) + raw
    return bytes(result)


@pytest.fixture
def dense(tmp_path, native_library):
    with open_text(tmp_path / 'dense.db', native_library) as t:
        t.upsert_batch((i, 'common ' * (i % 3 + 1) + 'other ' * (i % 7), {})
                       for i in range(256))
        t.rebuild_block_max(block_size=16)
        yield t


def test_single_bitmap_is_exact_and_deduplicates(dense):
    suffix, params = ' AND d.id % 2 = ?', [0]
    statement = 'SELECT id FROM documents WHERE id % 2 = ?1'
    with dense._lease() as c:
        expected = run(c, suffix, params)
        for plan in (statement, grouped(statement),
                     statement + ' UNION ALL ' + statement):
            hits, stats = run(c, suffix, params, plan)
            assert hits == expected[0]
            assert stats['filter_mode'] == 1
            assert stats['filter_prepare_bytes'] == 32
            assert stats['filter_blocks'] == 0
            assert stats['filter_checks'] > 0
            assert stats['filter_prepare_rows'] in (128, 256)


def test_grouped_intersection_uses_numbered_params(dense):
    suffix, params = ' AND d.id % 2 = ? AND d.id % 3 = ?', [0, 1]
    statements = ('SELECT id FROM documents WHERE id % 2 = ?1',
                  'SELECT id FROM documents WHERE id % 3 = ?2')
    with dense._lease() as c:
        expected = run(c, suffix, params)[0]
        for order in (statements, tuple(reversed(statements))):
            hits, stats = run(c, suffix, params, grouped(*order))
            assert hits == expected
            assert stats['filter_mode'] == 1
            assert stats['filter_prepare_bytes'] == 64
            assert stats['filter_prepare_rows'] == 128 + 85
            assert stats['filter_blocks'] == 0


def test_empty_group_stops_without_partial_results(dense):
    with dense._lease() as c:
        hits, stats = run(c, ' AND d.id > ?', [999], grouped(
            'SELECT id FROM documents WHERE id > ?1',
            'SELECT id FROM documents'))
        assert hits == []
        assert stats['filter_mode'] == 1
        assert stats['filter_prepare_rows'] == 0
        assert stats['candidates_scored'] == stats['filter_checks'] == 0


def test_missing_term_validates_but_does_not_materialize(dense):
    with dense._lease() as c:
        hits, stats = run(c, ' AND d.id > ?', [9], grouped(
            'SELECT id FROM documents WHERE id > ?1'), term='absent')
        assert hits == []
        assert stats['filter_prepare_rows'] == stats['filter_prepare_bytes'] == 0
        with pytest.raises(sqlite3.OperationalError):
            run(c, ' AND d.id > ?', [9], grouped('DELETE FROM documents'), term='absent')


def test_sparse_high_ids_use_sorted_list(tmp_path, native_library):
    with open_text(tmp_path / 'sparse.db', native_library) as t:
        ids = [0, 11, 2**31, 2**32 - 2]
        t.upsert_batch((doc, 'common ' * (n + 1), {}) for n, doc in enumerate(ids))
        t.rebuild_block_max(block_size=16)
        suffix, params = ' AND d.id >= ?', [11]
        with t._lease() as c:
            expected = run(c, suffix, params)[0]
            hits, stats = run(c, suffix, params,
                'SELECT id FROM documents WHERE id >= ?1 ORDER BY id DESC')
            assert hits == expected
            assert stats['filter_mode'] == 2
            assert stats['filter_prepare_bytes'] == len(ids) * 4
            assert stats['filter_prepare_rows'] == 3
            assert stats['filter_blocks'] == 0


@pytest.fixture(scope='module')
def small_library(tmp_path_factory):
    path = tmp_path_factory.mktemp('bmw-small-cap') / 'bmw.so'
    command = ['cc', '-O2', '-std=c11', '-Wall', '-Wextra', '-Werror',
               '-Wno-misleading-indentation', '-ffp-contract=off', '-shared', '-fPIC',
               '-DBMW_ELIGIBLE_BYTES=64']
    if os.environ.get('FISSIONDB_SQLITE_INCLUDE'):
        command += ['-I', os.environ['FISSIONDB_SQLITE_INCLUDE']]
    command += [str(ROOT / 'src/text_bmw_native.c'), '-o', str(path), '-lm']
    subprocess.run(command, check=True, capture_output=True, text=True)
    return path


def test_sparse_overflow_reverts_to_exact_batches(tmp_path, small_library):
    with open_text(tmp_path / 'overflow.db', small_library) as t:
        t.upsert_batch((i * 1000, 'common ' * (i % 4 + 1), {}) for i in range(40))
        t.rebuild_block_max(block_size=16)
        suffix, params = ' AND d.id >= ?', [0]
        with t._lease() as c:
            expected, old_stats = run(c, suffix, params)
            hits, stats = run(c, suffix, params,
                'SELECT id FROM documents WHERE id >= ?1 ORDER BY id DESC')
            assert hits == expected
            assert stats['filter_mode'] == 3
            assert stats['filter_prepare_bytes'] == 64
            assert stats['filter_prepare_rows'] == 17
            assert {name: stats[name] for name in native.STAT_NAMES} == old_stats


def test_sparse_multi_group_fallback_is_bounded(tmp_path, small_library):
    with open_text(tmp_path / 'multi-overflow.db', small_library) as t:
        t.upsert_batch((i * 1000, 'common', {}) for i in range(40))
        t.rebuild_block_max(block_size=16)
        suffix, params = ' AND d.id >= ? AND d.id < ?', [1000, 20000]
        with t._lease() as c:
            expected, old_stats = run(c, suffix, params)
            hits, stats = run(c, suffix, params, grouped(
                'SELECT id FROM documents WHERE id >= ?1',
                'SELECT id FROM documents WHERE id < ?2'))
            assert hits == expected
            assert stats['filter_mode'] == 3
            assert stats['filter_prepare_bytes'] == stats['filter_prepare_rows'] == 0
            assert {name: stats[name] for name in native.STAT_NAMES} == old_stats


@pytest.mark.parametrize('plan', [b'', b'bad', struct.pack('<I', 0),
    struct.pack('<I', 33), grouped('SELECT id FROM documents') + b'x',
    struct.pack('<II', 1, 100) + b'SELECT 1', grouped('SELECT 0\0'),
    grouped('SELECT id,id FROM documents'), grouped('SELECT ?2'),
    grouped('DELETE FROM documents'), grouped('SELECT 1; DELETE FROM documents'),
    grouped('SELECT -1'), grouped('SELECT 4294967295'), grouped('SELECT 256'),
    grouped("SELECT '1'"), grouped('SELECT NULL'), grouped('SELECT 1.0')])
def test_bad_plans_and_ids_raise_without_writes(dense, plan):
    with dense._lease() as c:
        with pytest.raises(sqlite3.OperationalError):
            run(c, ' AND d.id >= ?', [0], plan)
        assert c.execute('SELECT count(*) FROM documents').fetchone()[0] == 256
        # The connection can immediately execute another exact query.
        assert run(c, ' AND d.id >= ?', [0])[0]


def test_eligibility_has_the_same_wal_snapshot(dense):
    with dense._lease() as c:
        baseline = run(c, ' AND d.id >= ?', [0], 'SELECT id FROM documents WHERE id >= ?1')[0]
        errors = []

        def mutate():
            try:
                dense.delete(255)
                dense.upsert(2000, 'common ' * 100, {})
            except BaseException as error:
                errors.append(error)

        thread = threading.Thread(target=mutate)
        thread.start()
        thread.join(timeout=10)
        assert not thread.is_alive() and not errors
        assert run(c, ' AND d.id >= ?', [0], 'SELECT id FROM documents WHERE id >= ?1')[0] == baseline
    with dense._lease() as c:
        after = run(c, ' AND d.id >= ?', [0], 'SELECT id FROM documents WHERE id >= ?1')[0]
        assert 2000 in [doc for doc, _ in after]
        assert 255 not in [doc for doc, _ in after]


def test_interrupt_while_enumerating_raises_and_recovers(dense):
    with dense._lease() as c:
        c.create_function('interrupt_eligibility', 1, lambda doc: (c.interrupt(), doc)[1])
        with pytest.raises(sqlite3.OperationalError, match='interrupt'):
            run(c, ' AND d.id >= ?', [0],
                'SELECT interrupt_eligibility(id) FROM documents WHERE id >= ?1')
        assert run(c, ' AND d.id >= ?', [0])[0]


def test_rare_terms_use_exact_batches_without_enumerating_broad_filter(tmp_path, native_library):
    with open_text(tmp_path / 'rare.db', native_library) as t:
        t.upsert_batch((i, 'common ' + ('rare ' if i < 3 else '') +
                       ('rarer ' if i == 1 else ''), {'group': 'all'}) for i in range(4096))
        t.rebuild_block_max(block_size=128)
        suffix, params = t._where({'group': 'all'})
        with t._lease() as c:
            def forbidden():
                pytest.fail('The broad eligibility stream must not execute for rare lexical candidates')

            c.create_function('forbidden_enumeration', 0, forbidden)
            plan = grouped('SELECT doc_id FROM metadata WHERE key=?1 AND forbidden_enumeration()')
            for terms, mode in ((['rare'], 'any'), (['rare', 'rarer'], 'any'),
                                (['common', 'rare'], 'all'), (['rare', 'rare'], 'any')):
                expected, old_stats = run(c, suffix, params, term=terms, mode=mode)
                hits, stats = run(c, suffix, params, plan, term=terms, mode=mode)
                assert hits == expected
                assert stats['filter_mode'] == 3
                assert stats['filter_prepare_rows'] == stats['filter_prepare_bytes'] == 0
                assert {name: stats[name] for name in native.STAT_NAMES} == old_stats
            # OR with a common term is broad and must still materialize.
            hits, stats = run(c, suffix, params, grouped('SELECT doc_id FROM metadata WHERE key=?1'),
                              term=['common', 'rare'], mode='any')
            assert hits == run(c, suffix, params, term=['common', 'rare'], mode='any')[0]
            assert stats['filter_mode'] == 1
            assert stats['filter_prepare_rows'] == 4096
