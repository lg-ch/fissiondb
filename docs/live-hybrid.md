# Atomic live hybrid overlay

`LiveHybridIndex` adds durable insertion, replacement and deletion to a **verified immutable 1024-dimensional cascade base**. It publishes text, global BM25 statistics, category and ordered metadata, replacement vectors and base exclusions in one SQLite WAL transaction. Searches read one complete published snapshot.

This is an experimental **bounded live overlay**. It does not yet compact replacement vectors into new cascade cells. Admission stops when the configured delta or base-assignment exclusion capacity is reached. It must not be presented as unlimited live ingestion or as a latency guarantee for every machine.

## Binding an existing collection

The application must first prove that the base vectors, immutable metadata columns and text rows have the same stable document IDs and metadata. Equal row counts do not prove semantic correspondence. The adapter’s immutable-file fingerprint detects ordinary file replacement or mutation; it is not a replacement for that preparation proof or a full content hash on every query.

```python
from fissiondb import TextIndex, LiveHybridIndex

# vector_query is a StaticCascadeQuery from the residual_cascade experiment.
# Its expected_text_generation is the ORIGINAL verified base generation.
text = TextIndex("collection/text.db", ordered_fields={"date": "timestamp"},
                 native_library="/absolute/path/libfission_text_bmw.so")
live = LiveHybridIndex(text, vector_query, refresh_interval=60)
live.prepare_base()  # Explicit initial construction; never hidden in search.
```

`prepare_base()` enumerates validated `(document_id, cell, position)` assignments into a disk-backed SQLite map. It checks that the map and text IDs cover one another, including documents with multiple assignments, before committing READY. It does not copy vectors. A failed or interrupted preparation rolls back and can be retried. Its full scan and on-disk map are an initial setup cost; calls after successful preparation return `False`.

The base files and columns must remain immutable. The base fingerprint, original text generation, metadata declarations and configured capacity limits persist in SQLite. On reopening, reuse the adapter’s **original base generation**, not the newer live text generation. The coordinator separately verifies the current published generation.

One coordinator holds an exclusive process-level file lock for its lifetime. Current `TextIndex` writers, including handles opened before the coordinator, are refused while it owns the collection. A persistent ownership marker also refuses direct writes after the coordinator closes. Readers remain available. Stop older software that does not implement this ownership protocol before enabling it; arbitrary SQL or edits to the underlying files are not supported.

## Accepted and visible mutations

```python
receipt = live.submit_upsert(
    123, "replacement document text", embedding,
    {"category": "manual", "date": "2026-11-23T12:00:00Z"},
    operation_id="import-batch-7-document-123",
    expected_revision=0,
)

# receipt.sequence is durable after submit returns, but may not be visible yet.
visible = live.wait_visible(receipt.sequence, timeout=90)

# Delete an existing or absent ID. Upsert can explicitly resurrect it later.
deleted = live.submit_delete(123, operation_id="delete-123-v2",
                             expected_revision=receipt.revision)
```

`LiveReceipt` is a frozen dataclass with `sequence`, `doc_id`, `revision`, `operation_id`, `accepted_at` and `visible`. `visible` describes the state when the receipt was returned; use `wait_visible` or `stats` for later visibility. IDs are stable uint32 IDs excluding `0xffffffff`. Replacement includes the entire text, vector and metadata object; omitted metadata is cleared. Vectors are normalized by the native helper and stored as 2048 bytes of float16.

Every request needs a nonempty operation ID of at most 256 UTF-8 bytes. Repeating the same operation ID and canonical payload returns the original receipt without replaying an old replacement over a newer one. A different payload for that operation ID raises `LiveConflict`. The journal keeps the digest and receipt permanently; published payloads are cleared. Consequently, operation-ID history itself occupies growing disk space.

Optional `expected_revision` is compared with the latest **accepted** document revision, including queued requests. An ID with no mutation history has revision zero even if it exists in the immutable base. A mismatch raises `LiveConflict` without accepting a mutation. Every accepted request advances its revision and sequence, including deletion of an absent ID. Deletion is therefore content-idempotent; repeating its operation ID is also transaction-idempotent. Upsert after deletion is explicitly allowed.

Deletion becomes effective in search at publication. It does not physically erase the immutable base vector or reclaim its disk space; that requires rebuilding or future compaction. Readers already on an older snapshot may finish against that snapshot.

`LiveBackpressure` means the request was **not accepted**. The pending journal may be full, or accepting the operation would exceed the delta/shadow limit. Retry after draining pending work when appropriate. Hitting the overlay limit requires a future compaction/rebuild workflow; waiting alone does not remove permanent base shadows.

## Publication and freshness

The default worker publishes when either:

- the number of pending operations reaches `max_batch`; or
- the oldest pending request reaches `refresh_interval` seconds.

It drains finite transactions after that trigger without sleeping for another interval between batches. The final partial batch of that drain is published too. `refresh_interval` accepts 60–300 seconds; each transaction contains at most 256 operations and is also bounded by payload bytes. The input is a durable queue, not an infinite iterator holding an open transaction.

This interval is a scheduling target, not a 1–5 minute SLA under overload, long-running writes or I/O failure. Observe `oldest_pending_age`, queue depth and errors. Acceptance uses WAL plus `synchronous=FULL`; durability still depends on the storage stack honoring flushes.

For explicit control, set `start_worker=False` and call `publish()` (alias `refresh()`). Each call publishes **one finite transaction** and returns the visible sequence. Loop while `stats()["pending"]` is nonzero to drain explicitly. `wait_visible(sequence, timeout)` returns `True` after publication, `False` after timeout, and raises on publication failure or coordinator closure.

A publication failure rolls back the transaction and records an error. Future acceptance and publication fail closed; previously published snapshots remain readable. A process death mid-transaction leaves the journal pending and SQLite recovers the previous complete snapshot; reopening can resume it. A persisted explicit publication error currently has no automatic reset/recovery API: inspect the failure and reconcile the database before operational recovery. Do not delete the error marker to conceal an unresolved failure.

## Query snapshot and ranking

```python
ids, scores, details = live.search(
    query_embedding, "literal search words",
    top_k=10, rank_window=100, lexical_window=100,
    where={"category": "manual", "date": {"gte": "2026-01-01T00:00:00Z"}},
)
```

All branches use one pinned SQLite read transaction:

1. Canonical text/BMW and metadata reflect the same committed generation. BM25 statistics are global; no independent segment BM25 rankings are fused.
2. The snapshot’s modified/deleted base assignments are passed to the cascade. The native path excludes them before prefix candidate selection. Fully shadowed cells do not consume the routing probe budget.
3. Eligible latest delta vectors are streamed from SQLite in batches of 256 and scored with the native base float16 rerank kernel. The outer SQL scan is the delta table alone: its `INTEGER PRIMARY KEY` supplies the document identity required by metadata predicates. It must not join the text-bearing document table, which can make SQLite scan the immutable corpus even for an empty delta.
4. Base and delta cosine results are merged into one dense ranking, with score-descending and ID-ascending ties. This ranking and the global lexical ranking are fused using RRF.

The previous base version cannot occupy the prefix pool or be reintroduced by fusion. Both a metadata update that stops matching the old filter and one that starts matching a new filter are handled by shadowing the old assignment and evaluating the replacement metadata. Filter fields must be supported by the immutable adapter’s declared columns; this first integration does not dynamically add base metadata column types.

Details include raw `lexical_ids`, `lexical_scores`, `dense_ids`, `dense_scores`, `visible_seq`, `accepted_seq`, `generation`, base counters, delta scoring and exclusion allocation. The returned accepted sequence is from the same snapshot; it may lag a concurrently accepted request. `total_ms` includes serialization wait, SQLite filtering, base query, delta scan and fusion. `delta_ms` includes delta filter compilation/execution, streamed scoring and the final merge/fusion.

Each native base handle supports one active search. Set `query_sessions=N` on
`LiveHybridIndex` to use a bounded pool of independent handles (default 1,
maximum `text.readers`, itself at most 16). Extra sessions use
`StaticCascadeQuery.fork()` to share immutable anchors, cell/metadata directories
and checksums. Each owns its IO ring and two 8 MiB buffers, plus query scratch.
`session_memory()` reports those native allocations separately from RSS/PSS.

Admission is FIFO and happens before leasing a SQLite reader. Each active
request pins its own complete snapshot. `session_wait_ms` measures admission
wait, also included in `total_ms`. Active sessions are bounded; waiting caller
threads are **not** bounded by this API, so a server must bound its admission
queue separately. Configure query budgets only while the pool is idle.

Publication does not acquire a query session or a reader slot: even when all
readers are occupied, the single writer can publish the next generation. WAL
readers retain their previous complete snapshot. This removes search
serialization when multiple sessions are configured; it does not remove disk,
memory-bandwidth or CPU contention. `query_sessions` is a runtime resource
choice and can change on reopening without changing the persistent limits.

## Capacity, memory and lifecycle

Defaults and hard limits for this first implementation:

| Resource | Default | Meaning |
| --- | ---: | --- |
| Pending journal | 4096 operations | Disk-backed queue; payloads are bounded by TextIndex document limits |
| Publication transaction | 256 operations | Also bounded by payload bytes |
| Latest delta vectors | 100,000 | 204.8 MB raw vector payload on disk, plus SQLite overhead |
| Shadowed base assignments | 4,194,304 | At most 32 MiB of packed uint64 exclusions per active search |
| Delta scoring batch | 256 vectors | 512 KiB of raw vectors per batch, plus bounded conversion/score buffers |
| Active query sessions | 1 | Opt-in up to `text.readers`; 16 MiB private native IO buffers per session, plus scratch |

Mutation limits are persisted and must match on reopening. Lower limits are supported. Deleting a delta vector frees delta capacity; shadowed original base assignments remain excluded permanently. Multiple assignments for a single base document each consume an exclusion entry. The base map, delta, journal and revision history are on disk.

These figures are **not a total RSS/cgroup guarantee**. Add SQLite connection caches, native candidate/rerank buffers, lexical eligibility working memory, Python allocations and OS page cache. The exact delta scan grows with the number of eligible overlay vectors, so measure latency as the delta fills. Compaction, bounded long-term operation-history retention and integration with mutable cascade cells remain future work.

`stats()` reports published and accepted sequences, current generation, pending count/bytes/age, current and reserved delta/shadow counts, publication time, worker native thread ID and error state, plus configured/active query sessions and waiting callers. `close()` stops and joins the worker, cancels waiting searches, waits for active API calls, closes its extra sessions and releases ownership. It leaves accepted pending operations durable for reopening; it does not implicitly publish them and does not close the supplied `TextIndex` or vector adapter. Close those handles after the coordinator.
