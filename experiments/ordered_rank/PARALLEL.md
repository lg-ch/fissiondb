# a6: explicit parallel rank evaluation and dense intersection

This opt-in serving candidate derives from the measured, immutable a5 snapshot.
It adds `FISSIONDB_EXPERIMENTAL_ORDERED_RANK_PARALLEL` and
`FISSIONDB_EXPERIMENTAL_ORDERED_RANK_DENSE`. The sidecar format and all ANN
parameters are unchanged. Standard builds do not enable these flags.

Configure after attaching the sidecar and before creating contexts:

```
int anchor_index_experimental_ordered_rank_threads(AnchorIndex*, int threads);
int anchor_index_experimental_ordered_rank_threads_get(AnchorIndex*);
```

The setter accepts1..4 and returns0/-1; default is1. The getter returns the
configured count or-1 without an attached sidecar. Configuration with active
contexts is refused. No environment variable silently enables parallelism.
Residual/ANN query contexts still use threads=1. The controlled4-thread run uses
CPUs5–8, CPUQuota400%, no swap and the same4,000,000,000-byte cgroup; its memory
reservations remain cache256MiB and context2.5GB inclusive of the shared BSI.

Workers read immutable blocks and independently allocate result containers.
After joining, the caller merges those containers in increasing block order.
A failed allocation causes all produced containers to be freed and the query
to fail closed. Per-query overhead is a16-byte table per block (~244KB for1B)
and approximately40KiB stack scratch per participating thread, plus normal
OpenMP runtime/thread resources. Actual process/cgroup memory must be measured;
these estimates are not a concurrent-client memory guarantee.

BSI output retains BITSET containers even below4096 selected IDs. When a BSI is
attached, the experimental group intersection preserves BITSET×BITSET results;
other representation pairs use CRoaring's original operation. This avoids
converting millions of IDs to ARRAY and expanding them again for the frozen
mask. Temporary/final dense bitmaps can each require roughly125MB at1B. Current
live metadata replacement, live OR and deletions remain exact; these operations
can still change container representation on modified blocks. No new live
throughput claim follows from this optimization.

The12-field BSI getter stays unchanged. A new getter requires a valid successful
snapshot and leaves the output untouched on invalid/failed contexts:

```
int anchor_query_experimental_ordered_rank_parallel_stats(AnchorQuery*,
                                                         uint64_t out[4]);
```

Fields: version1, configured_threads (0 when unattached), actual maximum team
size used by this query (0 when no block evaluation ran), and blocks evaluated.
Actual size distinguishes OpenMP thread-limit restrictions from the requested
configuration. Internal `AnchorFilterProfile` callers must now allocate56
uint64 fields; public fixed-size diagnostic getters retain their own sizes.
