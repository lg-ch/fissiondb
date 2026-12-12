"""Local multi-index search over pinned snapshots and common BM25 statistics.

The coordinator runs native searches sequentially within one request. Its caller
must bound concurrent requests. Index/session memory is shared with each open
Collection; this module neither opens indexes nor makes network requests.
"""
from contextlib import ExitStack
import fnmatch
import time

from .query import SearchQuery
from .text import _match, _integer
from . import _text_bmw as bmw
from . import _text_bmw_native as native
from .federation import DocumentKey, ScoredHit, ShardRanking, merge_ranked_shards, merge_hybrid_shards


def search_collections(collections, query, *, rank_window=100, lexical_window=None, rank_constant=60):
    """Return namespaced hits; one hybrid RRF after reducing both global branches."""
    if not isinstance(query, SearchQuery):
        query = SearchQuery.from_dict(query)
    selected = sorted((name, collection) for name, collection in collections.items()
                      if fnmatch.fnmatchcase(name, query.index_pattern))
    if not 1 <= len(selected) <= 64:
        raise ValueError('Pattern must resolve to 1..64 open collections')
    if len({str(c.directory) for _, c in selected}) != len(selected):
        raise ValueError('The same collection cannot be searched under multiple names')
    queries = {}
    for name, collection in selected:
        collection._check()
        queries[name] = query.validated(collection.mapping)
        selected[0][1].mapping.assert_compatible(collection.mapping, mode=query.mode, fields=query.where)
    top_k = query.top_k
    dense_window = top_k if query.mode == 'vector' else max(top_k, _integer(rank_window, 1, 10000, 'rank_window'))
    lexical_window = dense_window if lexical_window is None else _integer(lexical_window, top_k, 10000, 'lexical_window')
    if query.mode != 'text' and any(dense_window > c.vector.rerank for _, c in selected):
        raise ValueError('Dense rank window exceeds an index rerank budget')
    started = time.perf_counter()
    states, details, dense_pages, lexical_pages = {}, {}, [], []
    with ExitStack() as stack:
        # Canonical acquisition order prevents two pattern requests from leasing
        # one another's last query session/SQLite reader in opposite orders.
        for name, collection in sorted(selected, key=lambda pair: str(pair[1].directory)):
            live = collection.live
            stack.enter_context(live._call())
            session, wait = stack.enter_context(live._query_session())
            connection = stack.enter_context(collection.text._lease())
            state = live._checked(connection)  # establishes this index snapshot
            live._check_binding(session)
            states[name] = (collection, connection, session, wait, state)
        global_statistics = None
        snapshots = {}
        if query.mode != 'vector':
            documents = tokens = 0
            dfs, normalized = {}, None
            arithmetic = None
            for name, _ in selected:
                collection, connection, _, _, state = states[name]
                snapshot = bmw.state(connection)
                if not snapshot or snapshot['generation'] != state['generation'] or snapshot['format'] not in bmw.READ_FORMATS:
                    raise RuntimeError('Multi-index BM25 requires a current block-max projection on every index')
                current = bmw._normalize(connection, _match(query.text, 'any'))
                if current is None:
                    raise ValueError('Multi-index text query requires supported literal terms')
                if normalized is None:
                    normalized = current; arithmetic = snapshot['arithmetic']
                elif current != normalized or snapshot['arithmetic'] != arithmetic:
                    raise ValueError('Index tokenizers or BM25 arithmetic differ')
                documents += snapshot['documents']; tokens += snapshot['tokens']
                for term in set(current):
                    row = connection.execute('SELECT df FROM bmw_terms WHERE term=?', (term,)).fetchone()
                    dfs[term] = dfs.get(term, 0) + (row[0] if row else 0)
                snapshots[name] = snapshot
            global_statistics = dict(documents=documents, tokens=tokens, dfs=dfs)
        for name, _ in selected:
            collection, connection, session, wait, state = states[name]
            request = queries[name]
            snapshot_token = f"{state['generation']}:{state['visible_seq']}"
            lexical_result = ([], [], {})
            if query.mode != 'vector':
                suffix, params, streams = collection.text._where_plan(request.where)
                lexical_result = native.search(connection, _match(request.text, 'any'), 'any',
                    lexical_window, suffix, params, snapshots[name], library=collection.text.native_library,
                    filter_streams=streams, global_statistics=global_statistics)
                if lexical_result is None:
                    raise ValueError('Query is unsupported by the global BM25 scorer')
                ids, scores, counters = lexical_result
                lexical_result = (ids, scores, dict(counters, generation=state['generation'], backend='global-native-bm25'))
                lexical_pages.append(ShardRanking(name, 'local-pattern-query', 'common-global-bm25', snapshot_token,
                    tuple(ScoredHit(DocumentKey(name, int(doc)), float(score)) for doc, score in zip(ids, scores)),
                    exhausted=len(ids)<lexical_window))
            if query.mode != 'text':
                _, _, detail = collection.live._search_snapshot(connection, session, wait,
                    request.vector, request.text or '', top_k=top_k, rank_window=dense_window,
                    lexical_window=lexical_window, where=request.where, rank_constant=rank_constant,
                    lexical_result=lexical_result)
                ids, scores = detail['dense_ids'], detail['dense_scores']
                exhausted = False
                if len(ids) < dense_window:
                    # A short ANN result is not proof of exhaustion. Only this
                    # unusual path counts eligible rows to certify completeness.
                    suffix, params = collection.text._where(request.where)
                    count = connection.execute('SELECT count(*) FROM postings_docsize AS postings WHERE 1'+suffix, params).fetchone()[0]
                    if len(ids) != count:
                        raise RuntimeError('Incomplete dense window: increase this index probe/pool/rerank budgets')
                    exhausted = True
                dense_pages.append(ShardRanking(name, 'local-pattern-query', 'common-cosine', snapshot_token,
                    tuple(ScoredHit(DocumentKey(name, int(doc)), float(score)) for doc, score in zip(ids, scores)), exhausted))
                details[name] = detail
            else:
                details[name] = dict(text=lexical_result[2], generation=state['generation'], visible_seq=state['visible_seq'])
    shards = tuple(name for name, _ in selected)
    if query.mode == 'hybrid':
        hits = merge_hybrid_shards(dense_pages, lexical_pages, shards=shards, request='local-pattern-query',
            dense_score_space='common-cosine', lexical_score_space='common-global-bm25',
            rank_window=dense_window, lexical_window=lexical_window, top_k=top_k, rank_constant=rank_constant)
    else:
        hits = merge_ranked_shards(dense_pages if query.mode=='vector' else lexical_pages,
            shards=shards, request='local-pattern-query',
            score_space='common-cosine' if query.mode=='vector' else 'common-global-bm25', top_k=top_k)
    return dict(hits=[dict(index=hit.key.collection, id=hit.key.doc_id, score=hit.score) for hit in hits],
                stats=dict(total_ms=(time.perf_counter()-started)*1000, indexes=len(selected), mode=query.mode,
                           snapshots=details, global_bm25=global_statistics))
