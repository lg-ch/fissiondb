"""Bounded, deterministic reducers for partitioned retrieval (no networking).

Partitions of one ranking use comparable scores, not reciprocal ranks. Callers
must supply one response per logical shard, from a single selected replica, and
the same scoring contract. In particular, independently computed local BM25
statistics do NOT satisfy that contract. These checks validate declarations;
they cannot prove that a remote worker really used the declared model/stats.
"""
from dataclasses import dataclass
import heapq
from itertools import islice
import math

from .text import _integer


@dataclass(frozen=True, order=True)
class DocumentKey:
    """A collection namespace and its stable uint32 ID, preserved across shards."""
    collection: str
    doc_id: int


@dataclass(frozen=True)
class ScoredHit:
    key: DocumentKey
    score: float


@dataclass(frozen=True)
class ShardRanking:
    shard: str
    request: str
    score_space: str
    snapshot: str
    hits: tuple[ScoredHit, ...]
    # True only when ALL eligible documents were returned, not when an ANN
    # traversal happened to find fewer than the requested local window.
    exhausted: bool = False


def _name(value, label):
    if not isinstance(value, str) or not value or len(value) > 512:
        raise ValueError(f'{label} must be a nonempty string of at most 512 characters')
    return value


def _checked(pages, shards, request, score_space, window):
    _name(request, 'request')
    _name(score_space, 'score_space')
    if not isinstance(shards, (tuple, list)) or not 1 <= len(shards) <= 64:
        raise ValueError('Expected 1..64 logical shards')
    expected = {_name(shard, 'shard') for shard in shards}
    if len(expected) != len(shards):
        raise ValueError('Repeated logical shard')
    if not isinstance(pages, (tuple, list)) or len(pages) != len(shards):
        raise ValueError('One complete response per logical shard is required')
    seen_shards, seen_keys = set(), set()
    for page in pages:
        if not isinstance(page, ShardRanking):
            raise TypeError('Expected ShardRanking')
        if page.shard not in expected or page.shard in seen_shards:
            raise ValueError('Unexpected shard or duplicate replica response')
        seen_shards.add(page.shard)
        if page.request != request or page.score_space != score_space:
            raise ValueError('Query or scoring contract mismatch')
        _name(page.snapshot, 'snapshot')
        if type(page.exhausted) is not bool:
            raise ValueError('exhausted must be a boolean')
        if not isinstance(page.hits, tuple) or len(page.hits) > 10000:
            raise ValueError('Each shard must return a tuple of at most 10000 hits')
        if len(page.hits) < window and not page.exhausted:
            raise ValueError('Insufficient local rank window; fetch more candidates')
        previous = None
        for hit in page.hits:
            if not isinstance(hit, ScoredHit) or not isinstance(hit.key, DocumentKey):
                raise TypeError('Expected ScoredHit with DocumentKey')
            _name(hit.key.collection, 'collection')
            _integer(hit.key.doc_id, 0, 2**32-2, 'document ID')
            if isinstance(hit.score, bool) or not isinstance(hit.score, (int, float)) or not math.isfinite(hit.score):
                raise ValueError('Scores must be finite numbers')
            if hit.key in seen_keys:
                raise ValueError('Overlapping document ownership; resolve versions before reduction')
            seen_keys.add(hit.key)
            order = (-hit.score, hit.key)
            if previous is not None and order < previous:
                raise ValueError('Shard rankings must use descending score, then DocumentKey')
            previous = order


def merge_ranked_shards(pages, *, shards, request, score_space, top_k=10):
    """Return the global top-k of disjoint local lists, without score changes.

All scores must be higher-is-better in one common space (e.g. the same cosine
model/normalization, or BM25 with one global statistics manifest). Local top-k
is sufficient for exact reduction of exact rankings. This reducer does not
recover candidates missed by approximate local search, nor implement routing.
Missing shards, replica duplicates and overlapping IDs fail explicitly.
"""
    top_k = _integer(top_k, 1, 10000, 'top_k')
    _checked(pages, shards, request, score_space, top_k)
    streams = (map(lambda hit: (-hit.score, hit.key, hit), islice(page.hits, top_k))
               for page in pages)
    merged = heapq.merge(*streams)
    result = []
    for _, _, hit in merged:
        result.append(hit)
        if len(result) == top_k:
            break
    return tuple(result)


def merge_hybrid_shards(dense_pages, lexical_pages, *, shards, request,
                        dense_score_space, lexical_score_space, rank_window=100,
                        lexical_window=None, top_k=10, rank_constant=60):
    """Merge each branch globally, then apply RRF ONCE to the global windows.

Both branches for a shard must refer to its same pinned snapshot. Snapshot
tokens can differ between shards: this reports per-shard consistency, not a
distributed transaction. lexical_score_space must identify the GLOBAL BM25
statistics and tokenizer used during retrieval; re-scoring local top-k after
the fact is insufficient. Current TextIndex does not yet accept such external
statistics, so ordinary independent TextIndexes cannot directly use this path.
"""
    top_k = _integer(top_k, 1, 10000, 'top_k')
    rank_window = _integer(rank_window, top_k, 10000, 'rank_window')
    lexical_window = rank_window if lexical_window is None else _integer(
        lexical_window, top_k, 10000, 'lexical_window')
    rank_constant = _integer(rank_constant, 1, 1000000, 'rank_constant')
    dense = merge_ranked_shards(dense_pages, shards=shards, request=request,
                               score_space=dense_score_space, top_k=rank_window)
    lexical = merge_ranked_shards(lexical_pages, shards=shards, request=request,
                                 score_space=lexical_score_space, top_k=lexical_window)
    if {p.shard: p.snapshot for p in dense_pages} != {p.shard: p.snapshot for p in lexical_pages}:
        raise ValueError('Dense and lexical branches must use the same per-shard snapshot')
    # Validate document ownership across branches too: a document may appear
    # in both rankings, but must belong to the same logical shard in both.
    owners = {hit.key: p.shard for p in dense_pages for hit in p.hits}
    for page in lexical_pages:
        for hit in page.hits:
            if hit.key in owners and owners[hit.key] != page.shard:
                raise ValueError('Document ownership differs between branches')
    totals = {}
    for branch in (dense, lexical):
        for rank, hit in enumerate(branch, 1):
            totals[hit.key] = totals.get(hit.key, 0.) + 1. / (rank_constant + rank)
    keys = sorted(totals, key=lambda key: (-totals[key], key))[:top_k]
    return tuple(ScoredHit(key, totals[key]) for key in keys)
