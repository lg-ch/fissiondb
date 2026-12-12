# Native multi-index search

`AnchorSearchGroup` searches a pattern of loaded native indexes with persistent
query contexts and one bounded executor for the entire group. This is the live
product path used by the console. It preserves native vector updates, deletion,
categorical filters and exact ordered dates/int64 metadata.

```python
from fissiondb import AnchorSearchGroup, IndexMapping

mapping = IndexMapping(1024, "embedding-model-version", {
    "category": "keyword", "published_at": "timestamp",
})
# Indexes are already opened by the application; the group does not own them.
with AnchorSearchGroup(
    {"news-2026": news, "docs-2026": docs},
    mappings={"news-2026": mapping, "docs-2026": mapping},
    workers=4, max_requests=4, max_contexts=16,
    nprobe={"news-2026": 1024, "docs-2026": 1536}, rerank=400,
) as group:
    result = group.search(vector, pattern="*-2026", top_k=10, where={
        "category": ["research", "science"],
        "published_at": {"gte": "2026-01-01T00:00:00Z"},
    })
```

The probe values above illustrate explicit configuration, not recommended or
validated settings for an arbitrary corpus. Calibrate on a separate query set.

## Bounds, correctness and lifecycle

- `workers` limits simultaneous native calls across all callers. Every native
  context has one CPU thread. `max_requests` rejects excess requests immediately
  with `BlockingIOError`; it does not create an unbounded waiting queue.
- Contexts are reused by index and budget, with a bounded LRU. The per-context
  `context_memory_bytes` check is not a process RAM limit: indexes, filters,
  Python and kernel page cache also consume memory. Use a cgroup for a hard
  total limit, and apply CPU affinity explicitly if the user service does not
  have a delegated cpuset controller.
- Results have `(index, id)` identities. Two indexes may both contain local ID
  zero. Cosine scores are merged unchanged, with deterministic namespace/ID
  ties. Embedding model, dimension, metric and queried field types must agree.
- Exact local top-k lists suffice for exact union top-k. ANN candidate sets from
  independently built shards can differ from the candidate set of a rebuilt
  monolith. `complete=True` means every selected index succeeded; it is not a
  recall guarantee.
- A short or empty local page needs native snapshot/cardinality evidence.
  An older library without `anchor_query_snapshot` is refused in that case,
  with an actionable rebuild error. A failed shard fails the whole request;
  partial results are never labeled complete.
- Mutations are atomic within each index. Separate indexes do not share a
  transaction or a single snapshot. Native query contexts take read locks;
  ingestion/updates take the corresponding write lock. Persistent contexts can
  observe later inserts, metadata changes, vector updates and deletions.
- `close()` rejects new requests, drains admitted work, then closes contexts.
  Close the group before closing, unloading, packing or replacing its indexes.
  A console catalogue invalidates its group before those maintenance operations.

An index name denotes a logical shard. Supply **one selected replica per shard
per request**. Replica copies do not extend the corpus; sending a query to all
copies would duplicate hits and work. Different contexts on one mutable handle
are concurrent readers of the same handle, not independent reader replicas.
Disk/channel placement and replica selection remain outside this local group.

## Experimental global routing over frozen banks

`FrozenGlobalSearch` is an explicit experiment requiring a native library built
with `-DFISSIONDB_EXPERIMENTAL_GLOBAL_ROUTE`. It is not enabled by `make product`
and is not selected by the console. **Every live/fission handle is rejected,
including an empty live overlay.** This prevents silently dropping live data.
S3, multi-thread native contexts and adaptive local budgets are also rejected.

```python
from fissiondb.frozen_route import FrozenGlobalSearch

with FrozenGlobalSearch(
    frozen_indexes, mappings=mappings,
    global_probes=256, rerank=400, workers=4, max_requests=2,
) as group:
    result = group.search(vector, top_k=10)
```

The coordinator routes once in each bank and selects a single global top probe
budget over the union of representatives. Native execution accepts those cells
without scanning the representatives a second time. Scores are float cosine
against normalized loaded representatives. When a bank is loaded as int8,
representatives are interpreted as quantized vectors and renormalized: raw int8
dot products with different quantization scales are never compared across banks.
Consequently, this routing can differ slightly from the old local int8 routing.

Route tokens are bound to a query context and exact float32 query bytes, and
are single-use. Re-routing or an ordinary search invalidates the previous plan.
The Python API rejects plans from another context and closed handles; the native
API rejects wrong/stale tokens, altered queries and invalid/duplicate cells.
Native C callers still own context serialization and must never pass freed
pointers. Index files must remain immutable for the lifetime of an open handle.

The current maximum global probe budget is 4096. Normalization caches and route
buffers are included in the native allocation check, and contexts remain bounded
across callers. The global probe budget is a ceiling: banks may receive no probes
when other banks contain all selected representatives. That does not prove those
banks are empty. Responses identify their candidate-union scope explicitly.
Rerank budgets remain **per index**; global candidate scoring/reranking has not
been implemented. The experiment supports per-index `allowed_ids`; it does not
support live category/date metadata. Standard `AnchorSearchGroup` remains the
path for the full live feature set.

Routing the same total number of independently constructed representatives is
not proof of the same ANN answers as a rebuilt monolith. Measure recall and
latency against an exact oracle. A future live version needs a stable generation
identity, routed live representatives, a budget that explicitly covers the live
delta, and rejection/retry of obsolete plans across publication.

## Initial local qualification

The first qualification used **32,768 synthetic 64-dimensional vectors**, eight
appends, vector/metadata modifications and two deletions, with one merged index,
two true shards and four true shards. This is neither a 113M nor a 1B result.
64 held-out queries were each tested with and without category/date predicates.
Raw evidence is in `work/production-scale-20261206/multiindex/`.

| Layout / budget | Recall@10 |
| --- | ---: |
| Merged, 256 probes / 400 rerank | 97.578125% |
| 2 shards, 256 / 400 each | 100% |
| 2 shards, total 256 / 400 divided uniformly | 95.859375% |
| 4 shards, 256 / 400 each | 100% |
| 4 shards, total 256 / 400 divided uniformly | 93.515625% |

Dividing both budgets uniformly preserved neither recall nor equivalence to the
merged layout. Keeping budgets intact increases work but allows the scheduler to
use available cores. In the follow-up, all processes and child threads were
explicitly restricted to homogeneous GB10 CPU masks (5; 5–6; 5–8). With four
native workers and four concurrent clients:

| CPUs | Merged QPS / p95 | Four shards QPS / p95 |
| --- | ---: | ---: |
| 1 | 604.16 / 11.34 ms | 200.62 / 24.94 ms |
| 2 | 1113.93 / 5.00 ms | 385.40 / 12.75 ms |
| 4 | 1459.20 / 3.34 ms | 552.05 / 8.26 ms |

The recalls differ as shown above; these are not comparisons at equal recall.
Each CPU/worker case has 512 samples (128 query/filter pairs repeated four times)
under a 4 GB cgroup, no swap, retained caches and no simultaneous ingestion.
CPU-grid peak cgroup memory was at most 150,990,848 bytes, with no OOM. The initial
30-case run peaked at 305,680,384 bytes. Its `AllowedCPUs` property proved
ineffective, so it is classified as worker-limited rather than CPU-limited.
Opening, building, oracle generation and the first warming query are reported
separately. Context creation during later concurrent calls remains timed.
IDs and scores were identical for each configuration across worker/client/CPU
settings. These small cached runs do not establish production NVMe throughput,
ingestion interference, large-index capacity or replication performance.

## Frozen global-routing experiment

The opt-in experiment used a separate 32,768×64d frozen corpus, with a 512-anchor
monolith and four independently built 128-anchor banks. One distribution was
random; the other placed four separated clusters in four banks. No live overlay
or metadata filtering was used in this throughput comparison. All timings
include routing, global selection, native reads/reranking and the final merge.
The 36 cases have 256 samples each (64 queries repeated four times), four worker
threads, one or four clients, four pinned CPU cores and a 4 GB cgroup.

At four clients, the clustered distribution showed a useful allocation gain:

| Policy | Total probes | Mean recall@10 | QPS | p95 |
| --- | ---: | ---: | ---: | ---: |
| Four banks, uniform | 256 | 99.375% | 1002.86 | 4.570 ms |
| Four banks, global | 64 | 99.375% | 1548.43 | 3.411 ms |
| Rebuilt monolith | 64 | 99.84375% | 3143.91 | 1.561 ms |

The global allocation therefore delivered 54.4% higher throughput at the same
measured mean recall than uniform allocation in this clustered case. All 64
returned rankings and scores were identical for those two configurations. It did not
match the monolith. On random shards it was slower than uniform allocation and
did not consistently improve recall. Keep it opt-in and calibrate for the actual
partitioning; this is not a generally faster replacement for the product path.
Each bank still has a 400-candidate rerank cap, whereas the monolith has one such
cap. Equal total probes do not mean equal candidate/rerank work.

An independent audit recomputed recall against float64 exact cosine for all
9,216 rows and checked all 3,072 global selections against the exact union of
normalized representative scores. All selected-cell sets agreed, and returned
IDs/scores were stable across repeated calls and client loads. One oracle query
has a small top-10 boundary gap (1.317×10⁻⁶), recorded in the evidence rather than
removed. A bounded heap replaced the first O(K × probes) selection with
O(K log probes); the final 36-case rerun preserved every ID, score and selected
cell. Its peak RSS was 164,360,192 bytes; cgroup peak including cache was
223,047,680 bytes, without swap or OOM. Final evidence:
`work/production-scale-20261206/multiindex/frozen-global-a2/` and
`frozen-global-heap-audit.json`. The initial run and its exact audit remain
preserved. The final experimental library passes 20 tests including ordinary
multi-index and console CRUD; the library built without its flag passes the
ordinary tests and skips the unavailable experimental APIs.

The subsequent [standard product integration](validation/product-integration-20261206.md)
rebuilt all root binaries without experimental flags, passed409 ordinary tests
with8 explicit experimental skips, and validated the installed ARM64 wheel's
CRUD/pattern search and console assets from outside the repository. The console
does not require selecting one of the private benchmark libraries.
