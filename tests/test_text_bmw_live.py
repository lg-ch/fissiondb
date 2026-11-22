"""Incremental postings, moving BM25 statistics and concurrent publication."""
import concurrent.futures
import json
import math
import random
import threading

import pytest

from fissiondb import TextBatchError, TextIndex
from test_text_bmw import open_text


def exact(t, query, **kw):
    with t._lease() as c:
        a = t._search(c, query, kw.get('top_k', 10), kw.get('where'), kw.get('mode', 'any'), 'fts5')
        b = t._search(c, query, kw.get('top_k', 10), kw.get('where'), kw.get('mode', 'any'), 'block-max-wand')
    assert a[:2] == b[:2]
    assert b[2]['backend'] == 'block-max-wand'
    return b


def validate(t, docs):
    from fissiondb import _text_bmw as bmw
    with t._lease() as c:
        snapshot = bmw.state(c)
        assert snapshot['generation'] == int(c.execute("SELECT value FROM config WHERE key='generation'").fetchone()[0])
        assert snapshot['documents'] == len(docs)
        assert snapshot['blocks'] == c.execute('SELECT (SELECT count(*) FROM bmw_headers)+(SELECT count(*) FROM bmw_tails)').fetchone()[0]
        assert snapshot['terms'] == c.execute('SELECT count(*) FROM bmw_terms').fetchone()[0]
        assert snapshot['payload_bytes'] == (c.execute('SELECT sum(n) FROM (SELECT length(payload) AS n FROM bmw_data UNION ALL SELECT length(payload) FROM bmw_tails)').fetchone()[0] or 0)
        assert snapshot['postings'] == (c.execute('SELECT sum(df) FROM bmw_terms').fetchone()[0] or 0)
        assert snapshot['tokens'] == sum(bmw._sqlite_varint(r[0]) for r in c.execute('SELECT sz FROM postings_docsize'))
        for term, df in c.execute('SELECT term,df FROM bmw_terms'):
            ids = []
            for first, last, count, payload in c.execute('SELECT first_id,last_id,count,payload FROM bmw_headers JOIN bmw_data ON bmw_data.id=block_id WHERE term=? UNION ALL SELECT first_id,last_id,count,payload FROM bmw_tails WHERE term=? ORDER BY last_id', (term,term)):
                block, _, _ = bmw._unpack(payload, count)
                assert (block[0], block[-1]) == (first, last)
                assert count <= snapshot['block_size']
                ids.extend(block)
            assert ids == sorted(set(ids)) and len(ids) == df


@pytest.mark.parametrize('block_size', [16, 128])
def test_mixed_mutations_changing_length_and_idf(tmp_path, monkeypatch, block_size):
    from fissiondb import _text_bmw as bmw
    rng = random.Random(4921)
    docs = {}
    with open_text(tmp_path/'t.db') as t:
        t.rebuild_block_max(block_size=block_size)  # Enable once, even on empty index.
        monkeypatch.setattr(bmw, 'rebuild', lambda *a, **k: pytest.fail('full rebuild during live updates'))
        for turn in range(16):
            batch = []
            for _ in range(48):
                doc = rng.randrange(350) * 5
                body = ' '.join(rng.choices(['common','rare','word','café','NEW'], k=rng.randrange(0, 300 if turn%3 else 3)))
                # Repeated IDs and changes within the same ingestion transaction.
                batch.append((doc, body, {'group': str(doc%3)}))
                docs[doc] = body
            t.upsert_batch(batch)
            for _ in range(4):
                doc = rng.randrange(350) * 5
                t.delete(doc)
                docs.pop(doc, None)
            validate(t, docs)
            for q in ['common', 'rare word', 'common absent', 'café CAFE', 'NEW common', '']:
                for mode in ['all', 'any']:
                    exact(t, q, mode=mode, top_k=40, where={'group': str(turn%3)} if turn%2 else None)
        for doc in list(docs):
            t.delete(doc)
        validate(t, {})
        exact(t, 'common')
        t.upsert(2**32-2, 'common new')
        exact(t, 'common new')


def test_append_only_touches_term_tail_and_does_not_loosen_uniform_bound(tmp_path):
    with open_text(tmp_path/'t.db') as t:
        t.upsert_batch((i, 'common filler', {}) for i in range(20_000))
        t.rebuild_block_max()
        with t._lease() as c:
            before = c.execute('SELECT block_id,payload FROM bmw_headers JOIN bmw_data ON bmw_data.id=block_id WHERE term=? AND last_id<10000 ORDER BY last_id', ('common',)).fetchall()
        t.upsert_batch((i, 'common filler', {}) for i in range(20_000,20_256))
        state = t.stats()['block_max_projection']
        assert state['last_update']['blocks_read'] == 2
        assert state['last_update']['blocks_written'] <= 6
        with t._lease() as c:
            assert before == c.execute('SELECT block_id,payload FROM bmw_headers JOIN bmw_data ON bmw_data.id=block_id WHERE term=? AND last_id<10000 ORDER BY last_id', ('common',)).fetchall()
        result = exact(t, 'common')
        assert result[2]['candidates_scored'] == 10
        assert result[2]['blocks_decoded'] == 1
        assert t.search('common')[2]['backend'] == 'block-max-wand'


def test_metadata_only_changes_and_repeated_ids(tmp_path):
    with open_text(tmp_path/'t.db') as t:
        t.rebuild_block_max()
        t.upsert_batch([(0,'old',{}),(0,'new',{}),(0,'',{}),(1,'common',{})])
        validate(t, {0:'',1:'common'})
        t.upsert(1,'common',{'group':'yes'})
        assert t.stats()['block_max_projection']['last_update']['blocks_written'] == 0
        assert exact(t,'common',where={'group':'yes'})[0] == [1]
        exact(t,'old new')


def test_failed_live_patch_rolls_back_text_and_postings(tmp_path, monkeypatch):
    from fissiondb import _text_bmw as bmw
    with open_text(tmp_path/'t.db') as t:
        t.upsert(0,'common old')
        t.rebuild_block_max()
        saved = t.stats()['block_max_projection']
        def fail(*args, **kwargs):
            raise RuntimeError('patch interrupted')
        with monkeypatch.context() as patch:
            patch.setattr(bmw, '_store_tail', fail)
            with pytest.raises(TextBatchError) as exc:
                t.upsert(0,'new')
            assert exc.value.committed == 0
        assert t.stats()['block_max_projection'] == saved
        assert exact(t,'common old')[0] == [0]
        assert exact(t,'new')[0] == []
        t.upsert(1, 'new')
        exact(t,'new old')


def test_process_exit_mid_live_patch_recovers(tmp_path):
    import subprocess
    import sys
    path=tmp_path/'t.db'
    with open_text(path) as t:
        t.upsert(0,'old')
        t.rebuild_block_max()
    code='''
import os,sys
from fissiondb import TextIndex
from fissiondb import _text_bmw as bmw
with TextIndex(sys.argv[1]) as t:
    bmw._store_tail=lambda *a,**k:os._exit(19)
    t.upsert(0,'new')
'''
    assert subprocess.run([sys.executable,'-c',code,str(path)],check=False).returncode == 19
    with open_text(path) as t:
        assert exact(t,'old')[0] == [0]
        assert exact(t,'new')[0] == []
        t.upsert(0,'new')
        assert exact(t,'new')[0] == [0]


def test_queries_match_fts5_same_snapshot_while_writer_changes_average(tmp_path):
    with TextIndex(tmp_path/'t.db', cache_bytes=8*1024**2) as t:
        t.upsert_batch((i,'common short',{}) for i in range(600))
        t.rebuild_block_max()
        barrier=threading.Barrier(5)
        def writer():
            barrier.wait()
            for step in range(30):
                t.upsert_batch((600+step*10+i, 'common '* (1+step%3)+'long '* (1+step*7), {}) for i in range(10))
                t.delete(step)
        def reader(worker):
            barrier.wait()
            for i in range(40):
                exact(t, ['common','common long','short long'][i%3])
        with concurrent.futures.ThreadPoolExecutor(5) as pool:
            futures=[pool.submit(writer)]+[pool.submit(reader,i) for i in range(4)]
            for f in futures:
                f.result(timeout=60)
        assert t.stats()['documents']==870


def test_raw_extrema_bound_survives_extreme_average_changes():
    from fissiondb import _text_bmw as bmw
    rng=random.Random(993)
    for fused in [False,True]:
        arithmetic={'denominator_fma':fused}
        for _ in range(1500):
            rows=[(i,rng.randrange(1,10000),rng.randrange(10000,1_000_001)) for i in range(8)]
            avgdl=10**rng.uniform(-9,6)
            bound=bmw._upper(*bmw._extrema(rows), avgdl, arithmetic)
            assert all(bmw.impact(tf,dl,avgdl,fused)<=bound for _,tf,dl in rows)


def as_legacy_v3(t):
    """Test-only conversion to the previous physical layout, same exact data."""
    from fissiondb import _text_bmw as bmw
    with t._lease(True) as c:
        c.execute('BEGIN IMMEDIATE')
        for term,last,first,max_tf,min_tf,min_dl,max_dl,count,payload in c.execute('SELECT * FROM bmw_tails'):
            bmw._seal_payload(c,term,first,last,(max_tf,min_tf,min_dl,max_dl),count,payload)
        c.execute('DROP TABLE bmw_tails')
        state=bmw.state(c);state['format']=3;bmw._save(c,state)
        c.execute('COMMIT')


def test_upgrade_moves_only_partial_blocks_preserving_snapshot(tmp_path):
    with open_text(tmp_path/'t.db') as t:
        t.upsert_batch((i,'common word'+str(i%7),{}) for i in range(601))
        t.rebuild_block_max()
        as_legacy_v3(t)
        exact(t,'common word1')
        with t._lease() as c:
            old=t._search(c,'common word1',10,None,'any','block-max-wand')
            original=t.stats()['block_max_projection']
            current=t.upgrade_block_max()
            assert current['format']==4 and current['generation']==original['generation']
            assert current['payload_bytes']==original['payload_bytes']
            assert current['blocks']==original['blocks']
            assert current['tail_migration']['blocks_moved']==8
            assert t._search(c,'common word1',10,None,'any','block-max-wand')[:2]==old[:2]
        assert t.upgrade_block_max()==current
        t.upsert(900,'common word1')
        exact(t,'common word1')


def test_first_write_upgrades_legacy_without_full_rebuild(tmp_path,monkeypatch):
    from fissiondb import _text_bmw as bmw
    with open_text(tmp_path/'t.db') as t:
        t.upsert_batch((i,'common',{}) for i in range(600))
        t.rebuild_block_max();as_legacy_v3(t)
        monkeypatch.setattr(bmw,'rebuild',lambda *a,**k:pytest.fail('full rebuild'))
        t.upsert(600,'common new')
        assert t.stats()['block_max_projection']['format']==4
        exact(t,'common new')


def test_failed_tail_migration_preserves_v3(tmp_path,monkeypatch):
    from fissiondb import _text_bmw as bmw
    with open_text(tmp_path/'t.db') as t:
        t.upsert_batch((i,'common',{}) for i in range(600))
        t.rebuild_block_max();as_legacy_v3(t)
        def fail(*a,**k):raise RuntimeError('migration failed')
        with monkeypatch.context() as m:
            m.setattr(bmw,'_store_tail',fail)
            with pytest.raises(RuntimeError,match='migration failed'):t.upgrade_block_max()
        assert t.stats()['block_max_projection']['format']==3
        exact(t,'common')
        t.upgrade_block_max()
        exact(t,'common')


def test_append_seals_blocks_without_decoding_old_postings(tmp_path,monkeypatch):
    from fissiondb import _text_bmw as bmw
    with open_text(tmp_path/'t.db') as t:
        t.upsert_batch((i,'common filler',{}) for i in range(600))
        t.rebuild_block_max()
        with monkeypatch.context() as m:
            m.setattr(bmw,'_unpack',lambda *a,**k:pytest.fail('append decoded old postings'))
            t.upsert_batch((i,'common filler',{}) for i in range(600,1112))
        update=t.stats()['block_max_projection']['last_update']
        assert update['posting_rows_decoded']==0
        assert update['sealed_blocks_rewritten']==0
        assert update['blocks_sealed']==4
        exact(t,'common filler')


def test_stats_never_scans_text_content(tmp_path):
    import sqlite3
    with open_text(tmp_path/'t.db') as t:
        t.upsert_batch((i,'common',{}) for i in range(600))
        def deny_content_reads(action, table, *args):
            return sqlite3.SQLITE_DENY if action==sqlite3.SQLITE_READ and table=='documents' else sqlite3.SQLITE_OK
        for c in t._connections[1:]:
            c.set_authorizer(deny_content_reads)
        assert t.stats()['documents']==600  # FTS5 docsize before BMW build
        t.rebuild_block_max()
        assert t.stats()['documents']==600
        t.upsert(600,'')
        assert t.stats()['documents']==601
        t.delete(0)
        assert t.stats()['documents']==600
