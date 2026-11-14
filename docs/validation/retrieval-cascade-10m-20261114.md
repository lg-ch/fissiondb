# 10M retrieval: residual cascade versus the production scan

On DGX GB10, the **256 → 512-bit cascade reduces median retrieval latency by
39.4% and physical read bytes by 48.0%**, at a measured recall change of
−0.195 percentage points. This is an immutable research prototype; production
retrieval, its format, ingestion, filters and deletions have not been changed.
The page graph and page directory tested alongside it did not improve the
latency/recall tradeoff.

## Confirmed measurements

Same existing Qdrant/FineWeb-10B prefix: **10,000,000 vectors, 768 input dimensions,
18,320 cells, two assignments/document, original 512-bit residuals**. Search uses
one CPU thread pinned to CPU 17, 1,536 cells and 400 exact reranks. Both modes run
under a 1 GiB total cgroup limit with zero swap. Query generation and exhaustive
cosine GT are the existing independent gte-multilingual-base 512-query fixture.

Queries 0–63 were used to choose the configuration. Before inspecting outputs for
queries 64–511, the primary 4,000-assignment pool and secondary 8,000 pool were
frozen in [the confirmation plan](page-retrieval-20261114/confirmation-plan.json).
The repeat order is reference / cascade 4k / cascade 8k / cascade 8k / cascade 4k /
reference. Each pass uses the same deterministic shuffled query order. There are
3,072 searches, 512 distinct queries, two repeats per configuration. No heavy
benchmark was observed concurrently; the existing idle console remained running.

| Configuration | Recall@10 | Median | p95 | Physical bytes/query |
|---|---:|---:|---:|---:|
| Existing 512-bit cell scan | 96.9531% | 59.32 ms | 60.64 ms | 149.38 MB |
| Cascade 256→512, pool 4,000 | 96.7578% | 35.97 ms | 38.57 ms | 77.70 MB |
| Cascade 256→512, pool 8,000 | 96.9336% | 42.74 ms | 47.34 ms | 85.34 MB |

The **448 held-out queries** confirm the result independently of the development
panel: reference 97.4554% / 59.32 ms; pool 4k 97.2321% / 35.92 ms;
pool 8k 97.4330% / 42.65 ms. Their p95 values are 60.69, 38.50 and 47.19 ms.
The held-out recall differences are −0.2232 and −0.0223 percentage points.
These are measured tradeoffs, not a guarantee of identical recall on other data.

Both repeats return exactly the same IDs and scores within each configuration.
The cascade scans the same number of original assignments as the reference on
every query. At 4k, 499/512 queries retain the reference's exact top 10 ID set;
13 change, with 11 losing GT hits and one gaining. At 8k, 509/512 retain the same
set; two lose GT hits and one gains. The net difference is 10 and 1 GT hits,
respectively, out of 5,120 positions. Additional ordering differences concern
exactly tied float scores, with identical per-ID scores. The aggregation script
asserts repeat identity and equal scanned-assignment counts.

## RAM, IO and startup

MB/GB below are decimal. Search RSS observed at phase boundaries is 79.10 MB for
the reference and 84.34–84.39 MB for the cascade. Native cascade allocations,
including its two 8 MiB IO buffers and per-query workspaces, are 34.84 MB at 4k and
35.35 MB at 8k. These are allocation/snapshot measurements, not continuous RSS
sampling. No full code cache is loaded into RAM.

The cgroup's total memory, including charged file cache, was 63.09–65.69 MB at
reference phase ends and 68.83–70.60 MB at cascade phase ends. The kernel peak
across the entire confirmation sequence was 70.61 MB. File cache at those
boundaries was 3.69–6.25 MB. All memory.events OOM, OOM-kill, max and high counters
are zero; swap was disabled. RSS includes shared mappings whose pages can be
charged elsewhere, so it can exceed this cgroup's charged total.

| Mean submitted reads/query | Reference | Cascade 4k | Cascade 8k |
|---|---:|---:|---:|
| Initial contiguous cell reads | 1,536 | 1,536 | 1,536 |
| Selected suffix-page reads | 0 | 2,452.69 | 4,317.94 |
| Exact-vector reads | 400 | 400 | 400 |

**Fewer bytes do not mean fewer IO requests**: the cascade trades bandwidth and
scoring work for additional small suffix reads. This matters on IOPS-limited
storage. On this NVMe, prefix reads are 64.39 MB/query; suffix reads add 10.05 MB at
4k or 17.69 MB at 8k; the exact rerank adds 3.27 MB physically. Physical reads come
from `/proc/self/io`, not payload-size extrapolations.

Code/prefix/suffix reads use O_DIRECT. Cascade reranks also use O_DIRECT; the
reference uses its existing buffered rerank with fadvise eviction before each
query. Thus rerank IO paths differ; the comparison measures each complete path.
Device caches are not flushed. The native timings include IO, scoring, candidate
selection and exact rerank; Python call timing adds the call overhead.

The first-pass reference's mean scoring timer is 47.23 ms versus 20.25 ms for 4k.
This gain includes both reduced 512-bit scoring and a format-level checksum change:
reference validates XXH32 per 84-byte record; cascade validates whole prefix extents
and suffix pages using XXH64. It is **not an isolated SIMD kernel comparison**. A subsequent [512-bit control](cascade-depth-10m-20261114.md) also identifies costs omitted by the immutable prototype: per-record live-version/deletion checks, generic callbacks and the reference rerank bookkeeping. The end-to-end gain is not attributable to reduced precision alone.
IO can overlap scoring; internal timers should not be blindly added together.

Fixture opening takes 12.0–16.2 ms for the reference and 11.0–12.9 ms for the cascade,
outside search timing. The reference adapter loads a fully checkpointed,
append-only fixture directly; these are **not general production recovery times**.
There is no preload of the residual corpus.

## What changes in the representation

The 256-bit format separates each existing 84-byte assignment into a 36-byte prefix
(beta, gain and 256 sign bits) and a 48-byte secondary record (ID, vector offset,
remaining 256 bits and padding). Cell extents remain contiguous and 4KiB-aligned.
The first pass uses twice the partial residual contribution, retaining 4k or 8k
assignments. Their secondary pages are grouped and deduplicated before reading.
The original 512-bit score is then recomputed, followed by 400 distinct exact
vector reranks. The prefix is an approximate filter, so eliminating a candidate
can lose recall; the second pass cannot recover an eliminated candidate.

Payload stays 20M × 84 = 1.68 GB. Actual files are 757,092,352-byte prefix,
999,067,648-byte suffix and 16,680,688-byte metadata: **1.773 GB total**, excluding
the unchanged exact-vector journal. This is not compared with the original
arena's reserved capacity as if all reservation were useful payload.
Conversion of existing codes took 7.05 s; it did not rebuild routing, ingest raw
vectors or recompute embeddings. The source checkpoint hash, file sizes, mtimes
and inodes are checked before and after; the existing source writer lock is held.

## Other measured candidates and limitations

All following figures use the 64-query development panel, whose reference recall
is 93.4375%, not the full-panel 96.9531%.

- Corrected page graph: 8,192 pages gives 91.25% / 170.55 ms / 70.38 MB.
- Page directory with unchanged coarse routing: 8,192 pages gives 90.00% /
  62.78 ms / 76.67 MB; 16,384 pages gives 91.56% / 109.25 ms.
- 128-bit cascade, original multiplier 4: pool 16k gives 92.19% / 55.66 ms;
  pool 8k gives 91.25% / 40.76 ms. Multipliers 2 and 3 did not make it preferable to 256.

The early page prototypes used an incorrect reconstruction of the residual's
linear score; their geometry is explicitly rejected by the current format 4
reader. Corrected math tests include the anchor correction and tail dimensions.
Only the corrected geometry is used for the page figures above. Its negative
result is preserved, rather than promoted to the production engine.

The cascade is currently an immutable fixture prototype. Live fission, updates,
filters, deletes, concurrent search, other dimensions/corpora and x86 performance
are not validated for its split representation. Neither this experiment nor the
GB10 timings guarantee a particular latency on AWS or IOPS-limited volumes.

Twenty targeted tests passed: eight page/math/directory tests and twelve cascade
tests covering both 128/256 formats, exhaustive-pool equivalence to production,
page-boundary assembly, format rejection, checksums, source immutability and
prefix-scale validation. No production engine source was edited.

## Reproduce and audit

- [Prototype and layout](../../experiments/residual_cascade/README.md)
- [Frozen confirmation runner](page-retrieval-20261114/confirm.sh)
- [Full summaries, memory and identity checks](page-retrieval-20261114/confirmation-summary.json)
- [Aggregation script](page-retrieval-20261114/summarize.py)
- [Reference raw queries](page-retrieval-20261114/confirm-reference-a.jsonl.gz)
- [Cascade raw queries](page-retrieval-20261114/confirm-cascade-a.jsonl.gz)

The same directory preserves both repeats, build manifests, development sweeps,
failed page alternatives and hardware metadata. Run `python3 summarize.py` there
to regenerate the confirmation summary.
