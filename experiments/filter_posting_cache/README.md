# Bounded immutable metadata posting cache

Experimental opt-in build flag: `FISSIONDB_EXPERIMENTAL_FILTER_POSTING_CACHE`,
alongside `FISSIONDB_EXPERIMENTAL_FROZEN_FILTER_MASK` for query diagnostics.
Native-a3 derives from the unchanged filtering native-a2 snapshot. It changes
metadata loading and OR evaluation only; ANN budgets, exact filters and scores
are unchanged. Performance is not established by the small correctness fixture.

Each open BaseTags instance owns an LRU of decoded immutable Roaring payloads,
identified by offset, serialized size and checksum. Aliased tag keys reuse one
payload. Cached inputs are never mutated. Category/date groups still apply the
current `metadata_replaced`, live tags and tombstones on every query. Metadata
and vector updates therefore need no cache-key invalidation: only the immutable
base payload is cached, never the final filter or any live result.

The cache has a mutex and pinned reader references. Cold decodes are serialized;
eviction skips pinned entries. Each OR group uses incremental lazy union with
one cardinality repair before metadata subtraction. No query retains pins for
all of its inputs. Unknown/shared ownership is not admitted. Capacity charges
cover actual container allocation capacities, structures, entry bookkeeping
and a conservative64-byte allowance per allocation for allocator overhead. The
charged cache size is included in `anchor_index_bytes`. The explicit cache
limit is separate from the query-context budget. Existing uncached fallback
and query scratch still exist, so a cache limit alone is not a bound on total
memory across concurrent clients.

`base-tags.bin` remains read-only. Each acquisition checks the pinned FD's
device, inode, size, mtime and ctime against its validated opening identity;
changed sources fail the query. A miss retains the existing payload checksum,
portable-deserialization and range validation. Close frees the cache; a new
opening starts empty. No sidecar, corpus copy or predicate precomputation is
required. Cold novel payloads still incur their read/decode cost.

```c
int anchor_index_experimental_filter_cache(AnchorIndex*, uint64_t budget_bytes);
int anchor_query_experimental_filter_cache_stats(AnchorQuery*, uint64_t out[12]);
```

Configure before creating contexts; configuration with an existing context is
rejected. Zero disables storage and clears entries. The comparison fixes the
cache limit to1,000,000,000 bytes, query budget to1,000,000,000 bytes, and overall
cgroup cap to4,000,000,000 bytes. Configuration and diagnostics are experimental;
the standard build does not activate this path.

The getter requires a successful snapshot and reports per-query counters:

| Field | Meaning |
|---|---|
|0|Version1|
|1|Configured cache budget, bytes|
|2|Charged cache ownership at filter completion, bytes|
|3–6|Hits, misses, evicted entries, uncached fallbacks|
|7|Serialized payload bytes requested on misses|
|8|Cache ownership admitted during this query, bytes|
|9|Cache mutex acquisition wait, ns|
|10|Cold payload load/integrity/decode time, ns|
|11|Lazy OR and final repair time, ns|

The prior20-field filter profile remains available. Its payload-read counts
and bytes report actual miss reads, not cache hits. Timings are diagnostics
read after the served timer. Shared ownership and timing counters do not imply
multi-client capacity or a4GB aggregate limit for arbitrary numbers of contexts.

`tests/test_filter_posting_cache.py` checks aliases, live metadata changes,
tombstones, normal reopen, concurrent readers, eviction, tiny-budget fallback,
source modification rejection, API lifecycle and strict native-a2 search/CRUD
parity on a generated5,120×1,024 fixture.
