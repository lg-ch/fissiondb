# Experimental graph routing for frozen anchors

This opt-in experiment replaces the exhaustive **ingestion assignment** over
frozen anchors with the existing graph prototype. It is separate from
`experiments/ingest_graph/engine.inc`, which routes adaptive live Fission cells.
Search still uses its existing frozen-anchor and live-cell routing. No query
algorithm, journal format, vector encoding, or durability contract changes.

No 113M throughput improvement is established by this implementation alone.
The graph chooses an approximate pair of frozen anchors; assignment agreement,
end-to-end recall, concurrent search latency, throughput, and cgroup memory must
be measured together. Historical measurements of the adaptive-cell graph cannot
be attributed to this different path.

## Build and activation

Build a separate native library with `-DFISSIONDB_EXPERIMENTAL_FROZEN_ROUTING`,
adding `experiments/frozen_ingest_graph/router.c` to the ordinary `src/anchor.c`
and `src/anchor_live.c` compilation. The wrapper translation unit gives the
borrowed router distinct exported symbols, allowing both graph experiments to
coexist without collisions. Compiler optimization, architecture, and link flags
must match between measured baseline and graph runs.

The macro exposes instrumentation and the APIs below, but **does not activate
the graph**. A newly opened index uses the exhaustive scan until an explicit
successful prepare call. Without the macro, insertion follows the ordinary
implementation and has no graph dependency or timing instrumentation.

```c
int anchor_index_experimental_frozen_prepare(
    AnchorIndex *index, uint32_t ef, uint32_t degree, uint32_t build_ef);
int anchor_index_experimental_frozen_stats(
    AnchorIndex *index, uint64_t out[12]);
int anchor_index_experimental_frozen_route_pair(
    AnchorIndex *index, const float *vector,
    uint32_t graph_pair[2], uint32_t exact_pair[2], uint64_t *dot_count);
```

`prepare` does not require a live overlay, so read-only assignment diagnostics
can use the actual frozen anchors before insertion is attempted. With `ef=0`,
it frees any graph and selects exhaustive assignment. Nonzero `ef` requires
int8 anchors, M=2, at least two anchors, dimension at most 2048, `2 <= ef <= K`,
`4 <= degree <= 64`, and `degree <= build_ef <= 4096`. Unsupported profiles
return -1; they do not silently select a different approximate profile.

A successful call constructs the graph synchronously. An allocation/build
failure preserves a previously working profile. Changing only `ef` reuses the
existing graph; changing degree or build_ef builds a replacement before freeing
the old graph. This temporary coexistence must also fit the cgroup cap.
Building/loading is not part of served insertion latency when preparation is
done ahead of the trial: report that cost separately. There is no lazy build.

## Scoring and durable behavior

Frozen A8 anchors use one global quantization scale. The graph therefore borrows
the exact A8 bytes and uses a constant per-anchor scale of 1. Its scores are the
same float32-cast integer dots used by the prior exhaustive assignment; it must
not use the adaptive-cell graph's per-representative inverse norms. Ties prefer
the lower anchor ID, matching the original ascending scan and strict greater
comparison. Input normalization/quantization is unchanged.

Single insert, idempotent insert, update, and group-commit batch insertion use
this assignment path. Graph query failure falls back to the original exhaustive
assignment. The chosen IDs are ordinary frozen-anchor IDs and are stored with
the existing previous-offset chains. They remain valid for replay, fallback
search, packing, and compaction. Graph edges are derived and never persisted;
after reopening, callers must explicitly prepare a new graph to reactivate it.

The diagnostic `route_pair` compares graph and exhaustive assignment for one
input, with insertion's normalization and quantization. It neither appends data
nor increments the insertion timing counters. Without a prepared graph, both
pairs are exact and the returned graph dot count is zero. This compares routing
choices, not document recall.

## Concurrency, memory, and instrumentation

A mutex per index protects graph construction, profile changes, and mutable
query scratch. It is released before append/update acquires any journal lock.
The exhaustive fallback reads immutable anchors outside that mutex. Multiple
native writer threads can therefore share the same graph safely. As with other
index APIs, closing the index must not overlap any operation.

The graph borrows the resident anchors without copying them. Owned memory is
its graph structures, build workspace, query workspace, and K constant float
scales. `anchor_index_bytes` includes these allocations, but this remains an
allocation count, not total process RSS or page-cache consumption. Enforce and
report the total workload with a cgroup, including graph preparation and cache.

The stats API returns cumulative uint64 values in this order:

| Slot | Value | Unit / meaning |
|---:|---|---|
| 0 | calls | Insert/update/batch calls reaching routing preparation |
| 1 | rows | Requested rows across those calls |
| 2 | normalization_ns | Input normalization and quantization wall time |
| 3 | route_ns | Frozen routing wall time, including route mutex wait |
| 4 | append_ns | Native live append/update wall time |
| 5 | graph_rows | Rows routed by graph successfully |
| 6 | scan_rows | Rows routed by exhaustive scan |
| 7 | graph_dots | Anchor dot evaluations during successful graph routing |
| 8 | owned_bytes | Current graph, workspaces, and constant scales allocation |
| 9 | build_ns | Cumulative graph construction wall time |
| 10 | build_calls | Construction attempts, excluding ef-only changes |
| 11 | route_lock_wait_ns | Route mutex acquisition time; subset of slot 3 |

Timing slots are nanoseconds. Concurrent calls may overlap, so their accumulated
wall times are not elapsed trial duration. Slots are read atomically one at a
time; snapshots during insertion need not form a transactionally consistent
bundle. Take before/after snapshots with the writer quiescent for trial totals.

Rejected inputs can increment attempted calls/rows without publication. A late
invalid row in a batch can follow several successful routing operations, but
none of that batch is appended. Invalid-row normalization time is not included.
An idempotent single insert resolved by the early journal lookup never routes,
whereas the existing batch API routes before resolving individual receipts.
Compare fresh successful inserts for an unambiguous routing-time breakdown.

## Validation

`tests/test_frozen_ingest_graph.py` compiles its own instrumented library and
uses only small temporary bases. It covers exact pair agreement at exhaustive
graph ef, tied anchors, profile changes without rebuilding, unsupported float
mode, native concurrent writers, batch insertion, update/delete, compaction,
reopening, a process exiting without closing its journal, and a late NaN causing
an entire native batch to remain unpublished. Native search tests require
io_uring access; a restricted sandbox can deny context creation before queries.
