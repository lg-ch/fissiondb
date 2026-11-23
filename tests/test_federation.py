from dataclasses import replace
import random

import pytest

from fissiondb.federation import (DocumentKey, ScoredHit, ShardRanking,
                                  merge_ranked_shards, merge_hybrid_shards)
from fissiondb.text import reciprocal_rank_fusion


def hit(doc, score, collection='c'):
    return ScoredHit(DocumentKey(collection, doc), score)


def page(shard, hits, *, space='cosine:model1', snapshot='v1', exhausted=True):
    return ShardRanking(shard, 'request1', space, snapshot,
                        tuple(sorted(hits, key=lambda h: (-h.score, h.key))), exhausted)


def merge(pages, **kw):
    return merge_ranked_shards(pages, shards=('a', 'b'), request='request1',
                               score_space='cosine:model1', **kw)


def test_score_merge_keeps_strong_second_hit_ahead_of_weak_shard_winner():
    pages = [page('a', [hit(0, .99), hit(1, .98)]), page('b', [hit(2, .20)])]
    assert [h.key.doc_id for h in merge(pages, top_k=2)] == [0, 1]
    # Per-shard RRF erases the between-shard score difference.
    assert reciprocal_rank_fusion(([0, 1], [2]), top_k=2)[0] == [0, 2]


@pytest.mark.parametrize('k', [1, 10, 100])
def test_random_partition_merge_equals_global_order_with_ties(k):
    rng = random.Random(43)
    corpus = [hit(i, rng.randrange(20)) for i in range(400)]
    rng.shuffle(corpus)
    shards = tuple(str(i) for i in range(7))
    pages = []
    for i, shard in enumerate(shards):
        ordered = sorted(corpus[i::7], key=lambda h: (-h.score, h.key))
        pages.append(page(shard, ordered[:k], exhausted=len(ordered) <= k))
    result = merge_ranked_shards(pages, shards=shards, request='request1',
                                 score_space='cosine:model1', top_k=k)
    assert result == tuple(sorted(corpus, key=lambda h: (-h.score, h.key))[:k])


def test_collection_namespaces_do_not_collide():
    pages = [page('a', [hit(0, .8, 'first')]), page('b', [hit(0, .7, 'second')])]
    assert len(merge(pages, top_k=2)) == 2


@pytest.mark.parametrize('change', ['missing', 'replica', 'space', 'query', 'short',
                                   'overlap', 'order', 'nan', 'inf', 'id', 'snapshot'])
def test_bad_partition_responses_fail_explicitly(change):
    pages = [page('a', [hit(0, .9), hit(1, .8)]), page('b', [hit(2, .7)])]
    if change == 'missing': pages.pop()
    elif change == 'replica': pages[1] = replace(pages[1], shard='a')
    elif change == 'space': pages[1] = replace(pages[1], score_space='other-model')
    elif change == 'query': pages[1] = replace(pages[1], request='other-query')
    elif change == 'short': pages[1] = replace(pages[1], exhausted=False)
    elif change == 'overlap': pages[1] = page('b', [hit(0, .7)])
    elif change == 'order': pages[0] = replace(pages[0], hits=tuple(reversed(pages[0].hits)))
    elif change == 'nan': pages[1] = page('b', [hit(2, float('nan'))])
    elif change == 'inf': pages[1] = page('b', [hit(2, float('inf'))])
    elif change == 'id': pages[1] = page('b', [hit(True, .7)])
    elif change == 'snapshot': pages[1] = replace(pages[1], snapshot='')
    with pytest.raises((ValueError, TypeError)):
        merge(pages, top_k=2)


def test_global_hybrid_equals_unpartitioned_rrf():
    dense_scores = [1., .99, .98, .97, .96, .95]
    lexical_scores = [1., 3., 7., 4., 2., 6.]
    dense = [page(s, [hit(i, dense_scores[i]) for i in range(j, 6, 2)])
             for j, s in enumerate(('a', 'b'))]
    lexical = [page(s, [hit(i, lexical_scores[i]) for i in range(j, 6, 2)],
                    space='bm25:global-stats42') for j, s in enumerate(('a', 'b'))]
    actual = merge_hybrid_shards(dense, lexical, shards=('a', 'b'), request='request1',
                                dense_score_space='cosine:model1',
                                lexical_score_space='bm25:global-stats42',
                                rank_window=4, lexical_window=5, top_k=3)
    expected_ids, expected_scores = reciprocal_rank_fusion((
        sorted(range(6), key=lambda i: (-dense_scores[i], i))[:4],
        sorted(range(6), key=lambda i: (-lexical_scores[i], i))[:5]), top_k=3)
    assert [h.key.doc_id for h in actual] == expected_ids
    assert [h.score for h in actual] == expected_scores
    lexical[0] = replace(lexical[0], snapshot='v2')
    with pytest.raises(ValueError, match='snapshot'):
        merge_hybrid_shards(dense, lexical, shards=('a', 'b'), request='request1',
                           dense_score_space='cosine:model1',
                           lexical_score_space='bm25:global-stats42', top_k=1)


def test_hybrid_rejects_local_bm25_statistics_and_cross_branch_ownership():
    dense = [page('a', [hit(0, .9)]), page('b', [hit(1, .8)])]
    lexical = [page('a', [hit(1, 2.)], space='bm25:global'),
               page('b', [hit(0, 1.)], space='bm25:local-b')]
    options = dict(shards=('a', 'b'), request='request1', dense_score_space='cosine:model1',
                   lexical_score_space='bm25:global', rank_window=1, top_k=1)
    with pytest.raises(ValueError, match='contract'):
        merge_hybrid_shards(dense, lexical, **options)
    lexical[1] = replace(lexical[1], score_space='bm25:global')
    with pytest.raises(ValueError, match='ownership'):
        merge_hybrid_shards(dense, lexical, **options)
