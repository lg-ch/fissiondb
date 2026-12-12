# Experimental exact frozen eligibility mask

This opt-in experiment replaces the three eligibility checks in the frozen
residual scoring loop with one dense bit lookup. It changes no routing, score,
candidate budget, or recall setting. It does not shorten or release the existing
live read lock. No 113M latency or ingestion improvement is established by this
implementation or its small correctness tests.

Compile a separate library from `src/anchor.c` and `src/anchor_live.c` with
`-DFISSIONDB_EXPERIMENTAL_FROZEN_FILTER_MASK`. The default build contains none of
the additional state, allocation, or counter code. This macro is independent of
`FISSIONDB_EXPERIMENTAL_FROZEN_ROUTING`; enabling one does not enable the other.
It is not enabled by a product setting or Python binding.

## Eligibility and snapshots

When a residual query has a non-null `allowed` bitmap and more than 4,096 allowed
IDs, the context rebuilds a dense mask while holding the existing live read
lock. The ordinary filter has already had tombstones removed. The mask retains
only allowed IDs below the frozen base count that have no replacement vector.
Metadata-only replacements remain in frozen eligibility when their current
metadata matches the predicate. Replacement vectors and live IDs remain in the
original `allowed` bitmap for live search. Snapshot count, journal offset,
deleted count, and predicate cardinality also use the original state.

Every residual entry still passes its existing ID-range check before the mask
lookup. Scores, heap insertion, reranking, tracing, and merging retain their
original order. The mask is cleared and rebuilt for each eligible query; it is
never reused as a cached snapshot. Unfiltered queries, small exact-filter
queries, and non-residual queries retain their existing paths. Each context
owns its mask, frees it on close, and clears its active flag on query exit.

## Memory and timing

The optional allocation is `8 * ceil(frozen_count / 64)` bytes: 14,190,096 bytes
for 113,520,750 frozen vectors, or 125,000,000 bytes for one billion. This is
additional memory per query context; it is not a claim about total RSS or cgroup
memory. A context creation without a memory limit may allocate this amount.

The allocation follows the query's existing accounting, after mandatory
allocations and live scratch. With a configured limit, it preserves space for
both normal 8 MiB residual IO buffers, or for two copies of the largest aligned
frozen cell when larger. Insufficient budget or allocation failure declines the
optimization and keeps the original Roaring path. This conservative policy can
decline a mask that would fit with reduced IO buffers. It never shrinks the
buffers merely to enable the mask.

Mask clearing and construction are included in served `total_ms`. Separate
build nanoseconds are diagnostic only. Construction copies bitset containers by
words, fills run containers by ranges, and enumerates only sparse array-container
values. Shared containers are read without changing their ownership. Clearing
still writes the complete bounded mask; only actual replacement-vector records
are examined to clear bits. Metadata-only changes retain their vector bits.
Qualification must compare the complete served time and concurrent
ingestion, including mask construction, under the same memory cap and query
parameters. No load benchmark is part of this prototype's correctness tests.

## Diagnostic API

The experimental symbol is available only in the macro-enabled library:

```c
int anchor_query_experimental_frozen_filter_stats(
    AnchorQuery *context, uint64_t out[9]);
```

Read it only while that context is idle, using the same serialization as its
query API. Counters are cumulative except the last selected count; invalid
arguments return `-1`.

| Slot | Value |
|---:|---|
| 0 | Bytes owned by this context's mask, or zero when declined |
| 1 | Queries that built and activated the dense mask |
| 2 | Filtered residual queries falling back because no mask was allocated |
| 3 | Unfiltered residual queries using the original path |
| 4 | Frozen entries in batches passed to dense membership checking |
| 5 | Frozen entries in batches passed to original membership checking |
| 6 | Cumulative mask construction nanoseconds |
| 7 | Number of frozen IDs selected by the last query's mask, zero otherwise |
| 8 | Required mask bytes, including when allocation was declined |

Small exact filters do not increment the residual-query counters. Entry
counters are updated per batch: if a corrupt record stops scoring, the failing
batch's announced count can exceed the number of records actually examined.

The filtering candidate also exports:

```c
int anchor_query_experimental_filter_profile(AnchorQuery *context, uint64_t out[20]);
```

This profile describes the last successful query only. Read it while the context
is idle; invalid, failed, or not-yet-searched contexts return -1 without writing
the output. All times are integer nanoseconds. The slots are: version (1), total
metadata-filter time, requested base payloads, unique payload reads, payload
bytes read, read time, integrity-validation time, deserialization time, base OR
time, metadata-replacement exclusion time, live OR time, group AND time, skipped
payload aliases, peak temporary deduplication bytes, deduplication-allocation
fallback groups, mask-export time, vector-override clearing time, selected mask
IDs before clearing, removed vector overrides, and exported Roaring containers.
Existing mask counters remain cumulative. No Python binding change is required.

Base metadata combines each group's immutable payloads once per physical alias,
then excludes metadata replacements once, then adds current live tags. Alias
deduplication never crosses an AND-group boundary. Its pointer list is bounded
by the existing 65,536-key request limit (524,288 bytes on 64-bit systems); failed
allocation retains exact repeated reads. It neither caches decoded postings nor
relaxes the existing payload checksum, portable-format, or ID-range checks.

## Focused validation

`tests/test_frozen_filter_mask.py` builds both ordinary and experimental
libraries from the same source and loads each in a separate process. Its small
5,120-vector residual fixture compares exact result IDs, float score bits,
predicate snapshots, candidate diagnostics, entries read, and journal bytes across category/date
filters, allowed-ID intersections, empty filters, deletion, vector replacement,
metadata-only replacement, new live IDs and their update/deletion, context reuse after mutation, and
reopening. Additional cases exercise a declined allocation under a tight
budget and an invalid frozen ID. Native query tests require io_uring access.

This source is separate from the already sealed graph-ingestion ABBA campaign
snapshot in `work/fission-frozen-graph-113m-20261206/native/source`. That snapshot
and its running binary must not be changed or relabeled as testing this mask.
