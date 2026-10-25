# Optional RAM cache for adaptive live codes

The cache is disabled by default. It stores used live cell records in one shared
heap allocation, preserving their order, scales, checksums and anchor-specific
codes. Routing and exact reranking use the same code as NVMe retrieval. A query
can combine cached cells with the existing contiguous, bounded O_DIRECT reader.
Frozen residual files are not cached by this first implementation.

## What 100 million vectors actually cost

`100,000,000 * 512 / 8 = 6,400,000,000` bytes describes **one 64-byte code per
vector**, excluding scales, IDs, offsets and multiple assignments.

| Representation | Bytes per assignment | Two assignments, 100M vectors |
|---|---:|---:|
| Code bits only | 64 | 12.8 GB |
| Frozen record: ID + beta/gain + code | 72 | 14.4 GB |
| Adaptive live record, also journal offset + checksum | 84 | 16.8 GB |

Decimal GB are used above. 16.8 GB is approximately 15.65 GiB. The RAM snapshot
also has a 32-byte header and 16 bytes per cell; the exact allocation is
`32 + 16*K + 84*sum(cell.count)`. Each newly inserted vector has two assignments.
Updates and tombstones can leave extra used records until fission/compaction
removes them; measure the actual sum instead of assuming exactly `2*N`.

For 10M fresh vectors and 18,320 cells, the expected cache is 1,680,293,152 bytes
if there are exactly 20M used records. This is a formula, not a measured 10M
cache allocation. Anchors, live metadata, query buffers, allocator overhead and
kernel page cache are additional. The arena file can be substantially larger
because its slots also reserve free space and retired chunks; the cache excludes
that slack. It does not copy the original float vectors.

Residuals are anchor-dependent: beta is the projection onto the normalized int8
representative, and the quantized values describe `R(v) - beta*R(anchor)`.
The second assignment generally has different beta, gain and bits. Keeping only
one code for each document ID would change the candidate score and retrieval
coverage. The implementation deliberately retains both assignments.

## Python API

```python
# Reopen an adaptive collection with automatic packing disabled for measurement.
with AnchorIndex(root, root/'base.f16bin', residual_dir=root/'residual',
                 live_dir=root/'live', auto_pack_bytes=0) as index:
    index.flush_fission()
    needed = index.residual_cache_stats['required_bytes']
    info = index.cache_residual_codes(needed)  # explicit byte budget
    with index.context(nprobe=1536, rerank=400, threads=1) as query:
        ids, scores, stats = query.search(vector)
        print(stats['residual_cache'])  # cells and bytes scored from heap RAM
        print(stats['live']['code_reads'])  # zero for a fully cached snapshot
    index.cache_residual_codes(0)  # release it; normal NVMe IO resumes
```

An insufficient budget raises `MemoryError` before replacing an existing cache.
Loading validates each record checksum. Refreshing releases the old payload
before allocating its replacement; allocation or IO failure leaves safe NVMe
mode. Cache configuration requires all query contexts to be closed. It holds
the live write lock while reading the snapshot, so perform it at startup or in a
maintenance window. It never loads the original vectors into this cache.

The budget covers requested cache allocation bytes, including its directory,
not allocator bookkeeping, page tables or total process RAM. `index.memory_bytes`
and new query-context allocation budgets include the shared allocation. Every
query owns its normal ranking scratch and IO buffers; contexts do not duplicate
the cache. Enforce the full process limit with a cgroup.

The live RW lock pins cache pointers throughout a query. Appends, replacements
and fission publications invalidate only changed cells; future queries read those
cells from NVMe and continue using unaffected RAM cells. Deletes and metadata
changes are checked against current live state while scoring. An explicit reload
refreshes the snapshot. Compaction drops it, and reopening starts with it disabled.
This initial cache follows engine mutations; arbitrary external changes to the
code file are only checked when it is reloaded or read through the NVMe path.
No cache metadata or data format is persisted.

`index.residual_cache_stats` reports budget, allocation, payload, valid cells,
valid cached records and the bytes/records required for a fresh snapshot.
`query.search(...)[2]['residual_cache']` reports RAM hits in the last search.
The existing live IO counters and `stats['bytes']` count actual requested IO,
not cache hits; `entries` includes both RAM and disk records. The rerank reads
remain visible and still depend on NVMe performance.

## 10M measurement protocol and result

Use `tests/bench_residual_ram.py` on an isolated copy of the prepared adaptive
10M collection. Its library must be built from this branch; never overwrite a
reference benchmark binary or rebuild the reference data. Do not overlap this
run with another heavy benchmark or ingestion. Check permissions to the source
collection and query/GT files before starting.

Use one CPU5 search thread, a 2,500,000,000-byte cgroup with no swap, a
2,000,000,000-byte cache budget, 1,536 and 1,024 probes, 400 reranks and the 512
existing exact-GT queries. The script requires the process memory cap and checks
that all codes fit the explicit cache budget before measurement.

Run the modes in ABBA order: NVMe, RAM, RAM, NVMe, using shuffled copies of the
same queries. Every query requests fadvise eviction for the journal, row and code
files; device caches are not flushed. Both modes use the same 2.5GB process cap;
these results must not be labelled as the previous 1GB run. Assert identical IDs,
scores and candidate counts across all runs. RAM runs must have zero code reads;
NVMe runs must have all code reads direct. Exact reranks remain buffered journal
reads in both modes.

Report recall@10, p50/p95/p99, candidate entries, physical bytes read, code and
rerank reads, routing/scoring/IO times, cache allocation, RSS/cgroup peak and OOM
events. Report index-open and cache-load times separately from query latency.
Read and verify the full report rather than deriving a speedup from code bytes.
The 10M run completed on 2026-10-25: median latency fell 13.85–18.36%, with
identical IDs, scores and recall. Process RSS during searches was about 1.75 GB
with the cache, versus 75–86 MB from NVMe; the full cgroup peak including startup
file cache reached its 2.5 GB cap without OOM or swap.
See the [complete 10M comparison](validation/residual-ram-10m-20261025.md).

## Correction checks completed

147 selected regression cases pass, covering cache budget limits, shared query
contexts, mixed RAM/direct reads, anchor-specific codes, filters, updates,
deletions, fissions, compaction, reopening, corruption and residual dimensions.

A 1,000-vector 768d synthetic ABBA smoke run also completed: 22 cells, 2,000
assignment records, 168,384 allocated bytes including 168,000 payload bytes.
NVMe runs read 22 code cells per query; RAM runs read zero. IDs, scores and
candidate counts matched in all four runs and both probe settings. Exact rerank
reads remained on NVMe. The process had a 256 MiB memory cap with no swap.
See [the raw functional report](validation/residual-ram-20261025/smoke.json).
These small-run timings do not establish a production or 10M latency benefit.
