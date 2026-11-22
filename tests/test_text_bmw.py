"""Block-Max WAND equivalence, actual pruning, snapshot and recovery checks."""
import concurrent.futures
import random
import threading

import pytest

from fissiondb import TextIndex


def open_text(path):
    return TextIndex(path, cache_bytes=4*1024**2, readers=2)


def equivalent(t, query, **kwargs):
    reference = t.search(query, backend='fts5', **kwargs)
    accelerated = t.search(query, backend='block-max-wand', **kwargs)
    assert accelerated[0] == reference[0]
    assert accelerated[1] == pytest.approx(reference[1], rel=2e-14, abs=1e-20)
    assert accelerated[2]['backend'] == 'block-max-wand'
    return accelerated


@pytest.mark.parametrize('block_size', [16, 128])
def test_randomized_or_and_filters_varied_lengths(tmp_path, block_size):
    rng = random.Random(935)
    docs = []
    words = ['common'] + [f'w{i}' for i in range(24)]
    for i in range(1300):
        body = ' '.join(['common'] + rng.choices(words, k=rng.randrange(0, 120)))
        docs.append((i*3, body, {'category': str(i%7), 'year': 2000+i%25}))
    docs.extend([(6000, '', {}), (6001, 'café naïve alpha', {'category':'special'})])
    with open_text(tmp_path/'text.db') as t:
        t.upsert_batch(docs)
        build = t.rebuild_block_max(block_size=block_size)
        assert build['documents'] == len(docs)
        assert t.stats()['block_max_wand']
        for i in range(80):
            query = ' '.join(rng.sample(words + ['absent'], rng.randrange(1, 6)))
            where = None if i%3 else {'category': str(i%7), 'year': ('range', 2005, 2015)}
            equivalent(t, query, top_k=(1, 10, 100)[i%3], mode='all' if i%2 else 'any', where=where)
        equivalent(t, 'café CAFE naïve')
        equivalent(t, 'alpha absent', mode='all')
        equivalent(t, '!!!')
        equivalent(t, 'common', where={'missing': ('exists',)})
        equivalent(t, 'common', where={'category': []})


def test_real_block_pruning_without_global_early_exit(tmp_path):
    # Good first block, many bad blocks, exceptional last block: global maximum
    # remains competitive until the end, forcing use of local block bounds.
    docs = []
    for i in range(4096):
        body = ('common '*4 if i < 32 else 'common ' + 'filler '*100)
        if i >= 4064:
            body = 'common '*100
        docs.append((i, body, {}))
    with open_text(tmp_path/'text.db') as t:
        t.upsert_batch(docs)
        t.rebuild_block_max(block_size=32)
        ids, _, stats = equivalent(t, 'common')
        assert ids == list(range(4064, 4074))
        assert stats['blocks_pruned'] > 100
        assert stats['blocks_decoded'] <= 4
        assert stats['candidates_scored'] < 100


def test_uniform_frequent_word_scores_only_top_k(tmp_path):
    with open_text(tmp_path/'text.db') as t:
        t.upsert_batch((i, 'common filler', {}) for i in range(20_000))
        t.rebuild_block_max()
        ids, _, stats = equivalent(t, 'common')
        assert ids == list(range(10))
        assert stats['candidates_scored'] == 10
        assert stats['blocks_decoded'] == 1
        assert stats['global_terminations'] == 1


@pytest.mark.parametrize('operation', ['insert','update','delete'])
def test_mutation_maintains_projection_without_rebuild_and_reopen(tmp_path, operation):
    path = tmp_path/'text.db'
    with open_text(path) as t:
        t.upsert_batch((i, 'common old', {}) for i in range(100))
        t.rebuild_block_max()
        if operation == 'delete':
            t.delete(0)
        elif operation == 'update':
            t.upsert(0, 'changed', {})
        else:
            t.upsert(200, 'common new', {})
        assert t.stats()['block_max_wand']
        assert t.stats()['block_max_projection']['live_transactions'] == 1
        assert t.search('common', backend='block-max-wand')[2]['backend'] == 'block-max-wand'
        equivalent(t, 'common new changed')
    with open_text(path) as t:
        assert t.search('common',backend='block-max-wand')[2]['backend'] == 'block-max-wand'
        equivalent(t, 'common new changed')


def test_second_handle_mutation_is_detected(tmp_path):
    path = tmp_path/'text.db'
    with open_text(path) as a, open_text(path) as b:
        a.upsert(0, 'old')
        a.rebuild_block_max()
        assert b.search('old',backend='block-max-wand')[2]['backend'] == 'block-max-wand'
        b.upsert(1, 'new')
        assert a.search('new')[0] == [1]
        assert a.search('new',backend='block-max-wand')[2]['backend'] == 'block-max-wand'


def test_old_reader_snapshot_survives_mutation(tmp_path):
    with open_text(tmp_path/'text.db') as t:
        t.upsert(0, 'old')
        t.rebuild_block_max()
        with t._lease() as c:
            before = t._search(c,'old',10,None,'any','block-max-wand')
            t.upsert(0,'new')
            after = t._search(c,'old',10,None,'any','block-max-wand')
            assert before[:2] == after[:2]
            assert after[2]['backend'] == 'block-max-wand'
        assert t.search('new')[0] == [0]
        assert t.search('old')[0] == []


def test_failed_rebuild_preserves_previous_projection(tmp_path, monkeypatch):
    import fissiondb._text_bmw as bmw
    with open_text(tmp_path/'text.db') as t:
        t.upsert_batch((i,'common',{}) for i in range(300))
        t.rebuild_block_max()
        original=bmw._pack
        def fail(rows):
            raise RuntimeError('simulated failure during build')
        monkeypatch.setattr(bmw,'_pack',fail)
        with pytest.raises(RuntimeError, match='simulated'):
            t.rebuild_block_max()
        monkeypatch.setattr(bmw,'_pack',original)
        equivalent(t,'common')
        assert t.stats()['block_max_wand']


def test_concurrent_readers_of_projection(tmp_path):
    with open_text(tmp_path/'text.db') as t:
        t.upsert_batch((i,'common term'+str(i%10),{}) for i in range(1000))
        t.rebuild_block_max()
        barrier=threading.Barrier(4)
        def read(n):
            barrier.wait()
            for _ in range(10):
                equivalent(t,'common term'+str(n))
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            for future in [pool.submit(read,n) for n in range(4)]:
                future.result(timeout=30)


def test_bm25_also_matches_independent_oracle(tmp_path):
    from test_text import oracle
    docs = ['rare rare common','rare common common common','common other',
            'common','other other','different','else','last']
    with open_text(tmp_path/'text.db') as t:
        t.upsert_batch((i,body,{}) for i,body in enumerate(docs))
        t.rebuild_block_max()
        for query in ('rare','common','rare common','absent'):
            ids,scores,_=t.search(query,top_k=8,backend='block-max-wand')
            expected,values=oracle(docs,query)
            assert ids==expected
            assert scores==pytest.approx([values[i] for i in ids],rel=1e-12)


def test_auto_prefers_short_lists_but_explicit_bmw_remains_available(tmp_path):
    with open_text(tmp_path/'text.db') as t:
        t.upsert_batch((i,'common rare' if i==100 else 'common',{}) for i in range(1000))
        t.rebuild_block_max()
        assert t.search('rare')[2]['fallback_reason']=='small_posting_lists'
        assert t.search('common')[2]['backend']=='block-max-wand'
        equivalent(t,'rare')


def test_runtime_mismatch_falls_back_without_stale_scores(tmp_path):
    import json
    with open_text(tmp_path/'text.db') as t:
        t.upsert_batch((i,'common',{}) for i in range(600))
        t.rebuild_block_max()
        with t._lease(True) as c:
            saved=json.loads(c.execute("SELECT value FROM config WHERE key='block_max_wand'").fetchone()[0])
            saved['arithmetic']['machine']='different-cpu'
            c.execute("UPDATE config SET value=? WHERE key='block_max_wand'",(json.dumps(saved),))
        result=t.search('common')
        assert result[2]['fallback_reason']=='projection_arithmetic_mismatch'
        assert result[0]==list(range(10))
        with pytest.raises(RuntimeError,match='arithmetic'):
            t.search('common',backend='block-max-wand')


def test_unavailable_fma_keeps_fts5_working(tmp_path, monkeypatch):
    import fissiondb._text_bmw as bmw
    with open_text(tmp_path/'text.db') as t:
        t.upsert_batch((i,'common',{}) for i in range(600))
        t.rebuild_block_max()
        monkeypatch.setattr(bmw, '_fma', None)
        result = t.search('common')
        assert result[0] == list(range(10))
        assert result[2]['fallback_reason'] == 'fused_arithmetic_unavailable'
        with pytest.raises(RuntimeError, match='arithmetic'):
            t.rebuild_block_max()
        assert t.search('common', backend='fts5')[0] == list(range(10))


def test_old_reader_survives_new_projection_publication(tmp_path):
    with open_text(tmp_path/'text.db') as t:
        t.upsert_batch((i,'old',{}) for i in range(600))
        t.rebuild_block_max()
        with t._lease() as c:
            before=t._search(c,'old',10,None,'any','block-max-wand')
            t.upsert(0,'new')
            t.rebuild_block_max()
            after=t._search(c,'old',10,None,'any','block-max-wand')
            assert before[:2]==after[:2]
        assert t.search('new',backend='block-max-wand')[0]==[0]
        equivalent(t,'old')


def test_process_exit_mid_rebuild_keeps_previous_snapshot(tmp_path):
    import subprocess
    import sys
    path=tmp_path/'text.db'
    with open_text(path) as t:
        t.upsert_batch((i,'common',{}) for i in range(600))
        t.rebuild_block_max()
    code='''
import os,sys
from fissiondb import TextIndex
import fissiondb._text_bmw as bmw
with TextIndex(sys.argv[1]) as text:
    bmw._pack=lambda rows:os._exit(17)
    text.rebuild_block_max()
'''
    result=subprocess.run([sys.executable,'-c',code,str(path)],check=False)
    assert result.returncode==17
    with open_text(path) as t:
        assert t.stats()['block_max_wand']
        equivalent(t,'common')


def test_sparse_ids_at_uint32_boundary(tmp_path):
    with open_text(tmp_path/'text.db') as t:
        t.upsert_batch([(0,'common',{}),(2**32-2,'common rare',{'tag':'last'})])
        t.rebuild_block_max()
        equivalent(t,'common rare')
        equivalent(t,'common',where={'tag':'last'})
