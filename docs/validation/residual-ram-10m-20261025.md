# Qdrant 10M: optional RAM residual snapshot versus NVMe

Measured on 2026-10-25, DGX GB10, ARM Cortex-X925 CPU5, one search thread.
The cache improves median latency by **13.85–18.36%** on this NVMe, while
preserving every returned ID, score and candidate count. It removes 96.75–97.81%
of physical read bytes. The residual scoring work and 400 exact-vector reads remain.

## Comparable measurements

The same independent copy of the adaptive Qdrant/FineWeb-10B prefix is used:
10,000,000 vectors in 768 dimensions, 18,320 cells, two assignments per vector,
512-bit residuals, capacity 1,536, maximum 300,000 cells. There is no ingestion.
The 512 independent gte-multilingual-base queries use the existing exhaustive
cosine GT over exactly these 10M vectors. GT/query hashes are in the raw report.

Four passes run in NVMe/RAM/RAM/NVMe order. Each pass runs all 512 queries at
1,536 and 1,024 probes with a reproducible shuffled order. Each table entry pools
1,024 searches (two repeats of 512 distinct queries), not 1,024 distinct queries.
There are 4,096 searches in total. Both modes have the same 2.5 GB cgroup cap and
zero swap. NVMe uses contiguous O_DIRECT code reads, QD64 with overlap; the RAM
snapshot preserves the record ordering. Both modes rerank 400 vectors from the
journal on disk. Each query requests fadvise eviction for code/journal/row files;
this does not flush device caches. Cache configuration and index opening are
outside the latency timer. These runs have a different memory cap from historical
1 GB measurements.

| Probes | Recall@10, both modes | NVMe p50 / p95 / p99 (ms) | RAM p50 / p95 / p99 (ms) | p50 reduction |
|---:|---:|---:|---:|---:|
| 1,024 | 95.8398% | 42.16 / 52.30 / 55.13 | 34.42 / 40.11 / 41.37 | 18.36% |
| 1,536 | 96.9531% | 60.37 / 72.21 / 76.32 | 52.01 / 55.72 / 58.05 | 13.85% |

The p95 reduction is 23.32% at 1,024 probes and 22.84% at 1,536. These are
single-machine measurements, not a cross-hardware latency guarantee. Individual
pass medians vary: NVMe 1,024 probes 46.58 then 41.81 ms; RAM 38.26 then 33.52 ms.
At 1,536 probes, NVMe is 63.07 then 60.05 ms and RAM 52.63 then 49.46 ms.
ABBA limits order bias but does not eliminate frequency, temperature or run variance.

## Actual memory and IO

All GB/MB below are decimal. Process RSS includes Python, the native engine,
shared libraries and its query scratch. The snapshot is shared across contexts,
but this benchmark uses just one context; it does not establish concurrent QPS.

| Measurement | NVMe | RAM snapshot |
|---|---:|---:|
| Process RSS sampled during searches | 74.58–86.25 MB | 1,746.66–1,751.24 MB |
| Cgroup charged memory sampled during searches | 59.88–73.88 MB | 1,734.84–1,741.29 MB |
| Cgroup file cache sampled during searches | 3.35–5.82 MB | 3.34–4.99 MB |
| Code cache allocation | 0 | 1,680,293,152 bytes |
| Code reads per query, 1,024 / 1,536 probes | 1,024 / 1,536 | 0 / 0 |
| Exact rerank reads per query | 400 | 400 |
| Mean physical bytes read, 1,024 probes | 100.69 MB | 3.27 MB |
| Mean physical bytes read, 1,536 probes | 149.38 MB | 3.27 MB |

The allocation consists of 1,680,000,000 payload bytes (20M assignment records
at 84 bytes each) and 293,152 directory/header bytes. All 18,320 cells are cached.
The process RSS and cgroup totals are different accounting views: RSS includes
shared file mappings whose pages can be charged to another cgroup, so do not
add them or assume cgroup.current must exceed process RSS.

RSS/cgroup search figures are sampled every 16 queries and at phase boundaries;
they are not guaranteed per-mode instantaneous maxima. The full-run kernel
cgroup peak is **2,499,997,696 bytes**, at the 2.5 GB cap, including file cache.
After opening, the process RSS was only 61.06 MB but the cgroup contained about
2.370 GB of file cache. After cache preload, process RSS was 1.745 GB and file
cache about 763 MB. Per-query fadvise removed this transient page-cache surplus
before the steady search samples above. There were **no OOM or OOM-kill events
and no swap**. The limit did trigger reclaim (112,810 memory.max events).
This experiment does not prove that total startup memory can be capped at the
steady search RSS without changing startup duration.

Index opening/recovery took **191.878 s**. Preloading the RAM snapshot took
**6.149 s**, including record validation. These are startup/maintenance costs,
not query latency. The current snapshot load requires closed query contexts.

## Interpretation and verification

The gain on this fast local NVMe is real but modest. At 1,536 probes the same
1.702M assignment records are scored in either mode (1.135M at 1,024). The mean
residual-scoring timer is about 44.05 ms from RAM versus 48.23 ms from NVMe at
1,536 probes. Reading codes from RAM does not remove this computation. Existing
IO, rerank and overlap timers can overlap; they must not be summed as independent
wall-clock components. Much lower disk traffic may help concurrency or slower
storage, but neither benefit is measured by this single-query experiment.

The service completed successfully from 11:58:07 to 12:04:50 Europe/Paris. The
runtime guard found no competing Python bench_ process at opening, phase
boundaries or every 16 queries; this is a sampled guard, not a continuous trace
of all host activity. Strict assertions checked IDs, scores and candidate counts
against the first NVMe run for every repeated query. RAM code reads were zero,
all NVMe code reads were direct, and all exact reranks remained on disk.
The source reference file sizes, identities, modification times and small-file
hashes still match the pre-copy manifest. The original reference was not edited.

Native engine: commit `5e12b00`; only the benchmark instrumentation changed.

- [Full report and memory samples](residual-ram-20261025/10m-report.json)
- [All 4,096 query measurements, gzip](residual-ram-20261025/10m-queries.jsonl.gz)
- [Copy, hashes and validation provenance](residual-ram-20261025/10m-provenance.json)
