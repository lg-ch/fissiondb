"""Global IDF/length bounds must match one physical union before local pruning."""
from contextlib import ExitStack
import math
import random
import sqlite3
import struct

import pytest

from fissiondb import _text_bmw as reference
from fissiondb import _text_bmw_native as native
from fissiondb.text import _match
from test_text_bmw_native import native_library, open_text


@pytest.fixture
def shards(tmp_path, native_library):
    rng = random.Random(921)
    groups = [[], []]
    for i in range(1400):
        terms = []
        if (i < 300 and i % 19) or (i >= 300 and i % 37 == 0):
            terms += ['alpha'] * (1 + i % 5)
        if (i < 300 and i % 11 == 0) or (i >= 300 and i % 2):
            terms += ['beta'] * (1 + i % 4)
        if i >= 300 and i % 7 == 0:
            terms += ['exclusive']
        if i % 13 == 0:
            terms += ['café']
        terms += rng.choices(['filler', 'other', 'more'], k=(i * 13) % 121 if i < 300 else i % 4)
        groups[i >= 300].append((i, ' '.join(terms), {'group': i % 7, 'year': 2000+i % 25}))
    with ExitStack() as stack:
        a, b, union = [stack.enter_context(open_text(tmp_path/name, native_library))
                       for name in ('a.db', 'b.db', 'union.db')]
        for index, rows in ((a, groups[0]), (b, groups[1]), (union, groups[0]+groups[1])):
            index.upsert_batch(rows)
            index.rebuild_block_max(block_size=16)
        yield a, b, union


def global_search(indexes, query, top_k=10, where=None, mode='any', *, require_pruned=False):
    with ExitStack() as stack:
        connections = [stack.enter_context(t._lease()) for t in indexes]
        snapshots = [reference.state(c) for c in connections]
        expression = _match(query, mode)
        terms = reference._normalize(connections[0], expression)
        stats = dict(documents=sum(s['documents'] for s in snapshots),
                     tokens=sum(s['tokens'] for s in snapshots), dfs={})
        for term in set(terms):
            stats['dfs'][term] = sum((c.execute('SELECT df FROM bmw_terms WHERE term=?', (term,)).fetchone() or (0,))[0]
                                    for c in connections)
        hits, counters = [], []
        for t, c, snapshot in zip(indexes, connections, snapshots):
            suffix, params, streams = t._where_plan(where)
            ids, scores, detail = native.search(c, expression, mode, top_k, suffix, params, snapshot,
                filter_streams=streams, global_statistics=stats)
            hits.extend(zip(ids, scores)); counters.append(detail)
        hits.sort(key=lambda hit: (-hit[1], hit[0]))
        if require_pruned:
            assert any(s['blocks_pruned'] or s['global_terminations'] for s in counters)
        return hits[:top_k], counters


@pytest.mark.parametrize('mode', ['any', 'all'])
@pytest.mark.parametrize('top_k', [1, 10, 100])
@pytest.mark.parametrize('where', [None, {'group': 3}, {'year': ('range', 2003, 2017)}])
def test_global_scores_and_pruning_equal_physical_union(shards, mode, top_k, where):
    a, b, union = shards
    for query in ('alpha beta', 'alpha', 'missing alpha', 'exclusive café cafe', 'missing', ''):
        hits, _ = global_search([a, b], query, top_k, where, mode)
        ids, scores, _ = union.search(query, top_k=top_k, where=where, mode=mode, backend='fts5')
        assert hits == list(zip(ids, scores))


def test_global_stats_are_used_before_pruning_not_just_posthoc_rescoring(shards):
    a, b, union = shards
    expected, _ = global_search([a, b], 'alpha beta', 10, require_pruned=True)
    local = []
    for t in (a, b):
        ids, scores, _ = t.search('alpha beta', top_k=10)
        local.extend(zip(ids, scores))
    local.sort(key=lambda hit: (-hit[1], hit[0]))
    assert local[:10] != expected
    # Global scoring actually changes which candidates survive the shard top-k.
    assert set(doc for doc, _ in expected) - set(doc for doc, _ in local)


def test_global_projection_live_tails_updates_and_deletions(shards):
    a, b, union = shards
    for t in (a, union):
        t.upsert(1410, 'alpha alpha beta café', {'group': 2, 'year': 2012})
        t.upsert(10, 'exclusive beta', {'group': 2, 'year': 2012})
        t.delete(19)
    for t in (b, union):
        t.upsert(1411, 'alpha exclusive', {'group': 3, 'year': 2020})
        t.delete(399)
    for query in ('alpha beta', 'exclusive', 'café cafe alpha'):
        hits, _ = global_search([a, b], query, 100)
        ids, scores, _ = union.search(query, top_k=100, backend='fts5')
        assert hits == list(zip(ids, scores))


def test_global_empty_and_zero_token_shards(tmp_path, native_library):
    with ExitStack() as stack:
        a, b, union = [stack.enter_context(open_text(tmp_path/name, native_library))
                       for name in ('a.db', 'b.db', 'union.db')]
        for t in (b, union):
            t.upsert_batch((i, '', {}) for i in range(10))
        for t in (a, b, union):
            t.rebuild_block_max(block_size=16)
        assert global_search([a, b], 'missing')[0] == []
        for t in (a, union):
            t.upsert(20, 'alpha', {})
        hits, _ = global_search([a, b], 'alpha')
        ids, scores, _ = union.search('alpha', backend='fts5')
        assert hits == list(zip(ids, scores))


def test_global_statistics_validation_and_64bit_corpus(shards):
    a, _, _ = shards
    with a._lease() as c:
        snapshot = reference.state(c)
        valid = dict(documents=snapshot['documents'], tokens=snapshot['tokens'],
                     dfs={'alpha': c.execute("SELECT df FROM bmw_terms WHERE term='alpha'").fetchone()[0]})
        bad = [dict(valid, documents=-1), dict(valid, documents=True),
               dict(valid, documents=snapshot['documents']-1), dict(valid, documents=2**63),
               dict(valid, tokens=0), dict(valid, tokens=math.inf), dict(valid, tokens=2**63),
               dict(valid, dfs={}), dict(valid, dfs={'ALPHA': 2}), dict(valid, dfs={'alpha': -1}),
               dict(valid, dfs={'alpha': 2**63}), dict(valid, dfs={'alpha': 1.5}),
               dict(valid, surprise=True)]
        for stats in bad:
            with pytest.raises((ValueError, TypeError, OverflowError)):
                native.search(c, _match('alpha', 'any'), 'any', 10, '', [], snapshot, global_statistics=stats)
        with pytest.raises(sqlite3.OperationalError, match='smaller than local DF'):
            native.search(c, _match('alpha', 'any'), 'any', 10, '', [], snapshot,
                          global_statistics=dict(valid, dfs={'alpha': 1}))
        # Corpus counts are not limited by the uint32 document IDs of each shard.
        ids, scores, _ = native.search(c, _match('alpha', 'any'), 'any', 10, '', [], snapshot,
            global_statistics=dict(documents=2**40, tokens=2**48, dfs=valid['dfs']))
        assert len(ids) == 10 and all(math.isfinite(score) and score > 0 for score in scores)


def test_global_protocol_rejects_truncation_and_invalid_df(shards):
    a, _, _ = shards
    with a._lease() as c:
        snapshot = reference.state(c)
        statistics = dict(documents=1400, tokens=100000, dfs={'alpha': 1000})
        raw = native._request(['alpha'], 'any', 10, snapshot, snapshot['arithmetic'], statistics)
        assert struct.unpack_from('<I', raw)[0] == native.GLOBAL_REQUEST_MAGIC
        # Full local header, global stats and global DF are independently bounded.
        for end in (48, 55, 63, 67, 71, 75, len(raw)-1):
            with pytest.raises(sqlite3.OperationalError):
                c.execute('SELECT fission_bmw_search(?,?,?)', (raw[:end], '', native._parameters([]))).fetchone()
        for offset, value in ((48, 1), (48, 2**64-1), (56, 2**64-1), (68, 1401)):
            malformed = bytearray(raw); struct.pack_into('<Q', malformed, offset, value)
            with pytest.raises(sqlite3.OperationalError):
                c.execute('SELECT fission_bmw_search(?,?,?)', (malformed, '', native._parameters([]))).fetchone()
        with pytest.raises(sqlite3.OperationalError, match='Trailing'):
            c.execute('SELECT fission_bmw_search(?,?,?)', (raw+b'x', '', native._parameters([]))).fetchone()
        repeated = bytearray(native._request(['alpha', 'alpha'], 'any', 10, snapshot, snapshot['arithmetic'], statistics))
        struct.pack_into('<Q', repeated, 64+12+len('alpha')+4, 999)
        with pytest.raises(sqlite3.OperationalError, match='Inconsistent global'):
            c.execute('SELECT fission_bmw_search(?,?,?)', (repeated, '', native._parameters([]))).fetchone()


def test_global_cannot_fallback_to_local_stats_or_unsupported_tokenization(shards):
    a, _, _ = shards
    with a._lease() as c:
        snapshot = reference.state(c)
        stats = dict(documents=1400, tokens=100000, dfs={'alpha': 1000})
        with pytest.raises(reference.ProjectionUnavailable, match='tokenization'):
            native.search(c, '"alpha-beta"', 'any', 10, '', [], snapshot, global_statistics=stats)
        c.create_function('fission_bmw_global_version', 0, lambda: 0)
        with pytest.raises(reference.ProjectionUnavailable, match='global_statistics_unsupported'):
            native.search(c, '"alpha"', 'any', 10, '', [], snapshot, global_statistics=stats)
