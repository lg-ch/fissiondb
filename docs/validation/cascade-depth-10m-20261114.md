# Cascade depth study: IO, precision and file-placement controls

The exact IO optimizations reduce the existing 256-bit / 8k cascade from
**47.35 to 41.09 ms median (−13.23%) on identical files**, with identical IDs,
scores, scored candidates and submitted bytes. The full 512-bit split format
also reaches **39.60 ms with the reference's exact top-ten ID sets and per-ID
scores**. Reducing the prefilter to 256 bits remains primarily a bandwidth tradeoff.
The intra-cell spatial reorder did not beat a byte-identical newly written copy.

These results concern an immutable research fixture. No production engine,
ingestion, filtering or deletion path was changed.

## Protocol and provenance

Same 10M Qdrant/FineWeb-10B fixture: 768 input dimensions, 1024-wide transform,
512-bit residuals, 18,320 cells, two assignments per document, 1,536 probes,
400 exact reranks. One CPU thread is pinned to CPU17 on DGX GB10. Query services
have a 1 GiB total cgroup limit and zero swap. Original index files remain
read-only; their checkpoint hash, inodes, sizes and mtimes are checked.

The 512 independent query-to-document embeddings and exhaustive cosine GT are
unchanged. Queries 0–63 select parameters; queries 64–511 are frozen for this
round's revalidation. **All 512 were already measured in the previous study**:
this is not a new, previously unseen query corpus. No document-to-document or
synthetic queries were substituted when new query assets were unavailable.

The final sequence is native / old256 / IO256 / fresh256 / 384 / 512, then the
reverse order. Fresh256 runs both 4k and 8k pools. There are **7,168 searches**,
512 distinct queries, and two repeats for each reported configuration. Parameters
and library hashes were [frozen before revalidation](cascade-depth-20261114/confirm-plan.json).
Builds, unit tests and other heavy experiments did not run concurrently with
these measurements. All final query repeats are deterministic within each
configuration; the complete service exited successfully.

## Same-file IO improvement

| 256-bit prefix, 8k pool | Median | p95 | Recall@10 | Physical MB/query | Suffix requests/query |
|---|---:|---:|---:|---:|---:|
| Previous binary, original files | 47.35 ms | 52.97 ms | 96.9336% | 85.34 | 4,317.94 |
| Coalescence + overlap + early rejection, same files | 41.09 ms | 45.75 ms | 96.9336% | 85.34 | 2,449.02 |

Adjacent suffix pages are submitted together, with a maximum 32-page extent and
**zero gaps**. The next batch is read while the current batch's checksums and
record assembly are processed. Existing two 8 MiB buffers are reused. The exact
512-bit rescore order remains unchanged. First-stage candidates already below
the heap cutoff need not be copied into a temporary candidate record.

The suffix request reduction is 43.28%. These are **submitted read requests**,
not a claim about the number of device-internal NVMe operations. Physical bytes
come from `/proc/self/io`. Prefix reads remain 1,536 and exact-vector reads 400.
All 512 queries preserve ranked IDs, scores, candidate counts, submitted suffix
bytes and physical read bytes between these two modes.

The development ablations separated coalescence, overlap and early rejection.
Coalescence supplies most of the gain; overlap adds a smaller gain; early
rejection alone is marginal. Bridging a one-page gap preserves results but reads
additional bytes for a small speed gain, so the selected configuration uses no gaps.

## Prefix lengths with newly written files

The following table uses new files for all three representations. The 256-bit
files are byte-identical to the originals, not spatially reordered. The native
row is the same production reference used above.

| Format and intermediate assignment pool | Recall@10 | Median | p95 | Physical MB/query |
|---|---:|---:|---:|---:|
| Native 512-bit cell scan | 96.9531% | 59.11 ms | 60.40 ms | 149.38 |
| 256 → 512, pool 4,000 | 96.7578% | 32.20 ms | 34.71 ms | 77.70 |
| 256 → 512, pool 8,000 | 96.9336% | 36.56 ms | 40.25 ms | 85.34 |
| 384 → 512, pool 3,200 | 96.9727% | 39.67 ms | 42.61 ms | 101.88 |
| Full 512 first pass, pool 800 | 96.9531% | 39.60 ms | 40.73 ms | 123.95 |

The 512 mode has no short-prefix elimination: with at most two assignments per
ID, 800 full-score assignments suffice for 400 distinct exact reranks in this
fixture. Its top-ten ID sets and per-ID float scores match the native reference
on **all 512 queries**. Ordering can differ only among exactly tied scores.

The 384 mode changes one query's ID set and gains one GT hit; no query loses a GT
hit in this panel. Its net recall gain is one position out of 5,120, not evidence
that approximate filtering is intrinsically more accurate. Filtering can remove
false positives from a finite rerank pool and occasionally admit a better document.
It remains approximate and could lose recall on other queries.

The 256 / 8k mode changes three ID sets, with two queries losing and one gaining
GT hits: net −1/5,120. At 4k, 13 sets change: 11 queries lose and one gains,
net −10/5,120. Both are measured quality tradeoffs, not lossless filters.

On the 448-query revalidation slice, native / 256-4k / 256-8k / 384 / 512 recall
is respectively 97.4554 / 97.2321 / 97.4330 / 97.4777 / 97.4554 percent.
Median latency is 59.10 / 32.13 / 36.45 / 39.59 / 39.57 ms. The selection used
only this round's 64 development queries, but the revalidation corpus was known
from the preceding study.

## Why the 512 control matters

The native-to-512 difference is **not a precision gain** or an isolated checksum
benchmark. The split immutable path combines:

- 68 bytes per assignment in the first pass rather than 84; IDs and vector
  offsets are fetched only for the selected assignments.
- Checksums over whole prefix extents and suffix pages, rather than XXH32 per
  original record.
- A compile-time specialized inline scorer with precomputed cell weights,
  rather than the native indirect callback and runtime codec dispatch.
- An immutable, append-only assumption that omits the native per-record
  current-version, deletion-bitmap and override checks.
- A top-ten final heap, rather than maintaining up to 400 sorted reference
  outputs; O_DIRECT reranks instead of buffered reranks plus fadvise eviction.

Both fixture paths already bypass the public API's outer live-index lock, so
**the gain must not be attributed to removal of lock contention**. Python wall
latency includes reference fadvise calls; the reference C timer starts after them.
Code/prefix/suffix IO uses O_DIRECT; device caches are not flushed.

Comparing 512 with 256/384 at the same immutable pipeline isolates prefix
precision much better than comparing a shortened prefix with the native engine.
A production integration must retain live version/deletion/filter correctness
and crash consistency. These measurements do not prove its eventual latency.

## File-placement control: spatial reordering rejected

We grouped paired records within each cell by prefix Hamming similarity, using
median splits and leaves of 64 or 128 records. All 84 bytes per paired record,
cell membership, anchors, extent offsets and sizes remain unchanged. A separate
copy using a leaf size larger than every cell is proven byte-identical by
[SHA256 of all three files](cascade-depth-20261114/identity-proof.json).

The alternating development sequence original / identity / reordered / reordered /
identity / original gave these 8k medians:

| Files, same optimized binary | Pass 1 | Pass 2 |
|---|---:|---:|
| Original | 42.09 ms | 41.84 ms |
| Byte-identical new copy | 37.26 ms | 37.29 ms |
| Reordered, leaf 128 | 37.50 ms | 37.78 ms |

The reorder saves approximately 0.95 MB/query and 3% of suffix requests, but does
not beat the identical copy. The large apparent gain is related to the file's
placement/storage state, not established as an effect of spatial clustering.
The experiment does not distinguish physical allocation, controller/flash state
or other device effects. **Do not add this effect to the causal IO-scheduler gain.**
The prior 42.7 ms figure is therefore not interchangeable with this study's
47.35 ms old-binary measurement; use the same-window controls.

## Extra candidates from already-read pages: negative on this NVMe

A second prefix heap holds 32k candidates. The primary heap alone defines the
suffix pages to fetch. Additional reservoir candidates are admitted only when
their complete secondary record is already covered by those pages, including
records crossing two pages. Thus suffix bytes and requests remain exactly fixed.

On the 64 development queries, a 2k primary pool improves from 92.8125% to
93.2813% recall, but latency increases from 30.15 to 37.59 ms. A plain 4k pool
already gives 93.4375% in 32.42 ms. At 8k, the reservoir increases scoring from
8,000 to approximately 19,693 assignments and costs about 9 ms without improving
recall on that panel. Allocation grows by roughly 7.2 MB per query.

This option is not selected for the fast-NVMe profile. Its lower IO budget may
matter elsewhere, but no limited-bandwidth or IOPS-capped hardware benchmark was
performed. The user cgroup does not expose the IO controller, so no simulated
throttling result is claimed.

## RAM, storage and scope

Observed phase-end process RSS is 79.38–79.39 MB native, 84.40–84.48 MB for 256,
85.66 MB for 384 and 86.86 MB for 512. Native allocation accounting is approximately
34.84–35.35 MB / 34.11 MB / 33.18 MB respectively for 256 / 384 / 512. RSS and
allocation differ because buffers are touched differently and shared library
mappings are included in RSS.

Cgroup charged totals, including file cache, range from 63.17 to 75.83 MB across
phase-end snapshots; the kernel peak for the entire confirmation service is
75.85 MB. All OOM/OOM-kill counters are zero, swap is disabled, and the 1 GiB cap
is not reached. These are snapshots plus a total cgroup peak, not continuous
per-mode RSS peaks. Shared mappings can be charged outside the service cgroup.

Each format preserves 84 bytes per assignment, before cell alignment:

| Prefix bits | Prefix bytes | Secondary bytes | Remaining sign bits |
|---|---:|---:|---:|
| 128 | 20 | 64 | 384 |
| 256 | 36 | 48 | 256 |
| 384 | 52 | 32 | 128 |
| 512 | 68 | 16 | 0 |

Conversion and repacking only rewrite existing codes; they do not ingest raw
vectors, choose new anchors or recompute embeddings. No general build-throughput
claim follows from their few-second conversion times. Prototype query paths
remain limited to the existing 1024-wide, two-assignment immutable fixture.
Other datasets/dimensions, x86, concurrent ingestion, filtering and deletions
remain unvalidated for this representation. No guarantee is made for AWS or a
particular cloud volume.

## Code and verification

48 targeted tests pass, with three intentional skips for the 512-only exact
ablation on other formats. Coverage includes all four layouts, full-pool
production equivalence, IO coalescence/pipelining, exact byte preservation,
checksums, page-boundary assembly, immutable inputs and bonus-page-set invariants.
The aggregation asserts identical outputs between repeats and exact preservation
of IDs, scores, candidate counts and suffix bytes by the IO optimization.

- [Prototype documentation](../../experiments/residual_cascade/README.md)
- [Final raw summary and all memory snapshots](cascade-depth-20261114/summary.json)
- [Recompute the summary](cascade-depth-20261114/summarize.py)
- [Frozen final runner](cascade-depth-20261114/confirm.sh)
- [Study plan, including known-query limitation](cascade-depth-20261114/study-plan.json)

The raw directory also preserves failed variants, all development sweeps,
placement controls, manifests and both confirmation repeats.
