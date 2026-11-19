# Lossless categorical latency improvements on the 113.5M static cascade

The existing MS MARCO cascade now has a faster category decoder and an optional
prefix-page reader. On **113,520,750 vectors, 1024 dimensions, GB10, one search
thread**, filtered median latency falls by **10.6–49.0%** at exactly the same
search settings. Returned ranked IDs, float scores and scored-candidate counts
match the frozen preceding library in every comparison.

The largest gain is the 0.01% predicate: **74.54 → 38.02 ms**, with physical
reads falling **153.91 → 29.62 MB/query**. Three category columns remain open.
Maximum observed query-end RSS is **328.82 MB**; peak RSS including opening is
**508.28 MB**. All search processes enforce a **1 GB total cgroup ceiling, no
swap**, with no OOM. The additional page-checksum directory takes **16.65 MB**
in RAM and on disk. Source vectors, cells and residual files are unchanged.

These changes are in the **immutable static cascade adapter**. Public/live API
integration, live fission consistency and performance on other hardware remain
separate work. This report does not establish a universal 100 ms guarantee.

## What changed

1. Packed categorical values are decoded in groups; predicates are translated
   to local palette ordinals once per cell. One-bit masks and category-to-cell
   bitmap expansion use word operations. Final mask counts accumulate locally.
   Validation still checks encoded values even when another field excluded the
   slot. The disk format and the default contiguous prefix reader are unchanged.
2. The optional paged reader prepares the next metadata batch while current
   prefix reads are in flight. It keeps two bounded masks and the original
   two vector IO buffers. Only cells where eligible records touch at most 25%
   of prefix pages switch to selected-page IO; all others retain contiguous
   whole-cell reads. Adjacent needed pages coalesce, and boundary records read
   both pages. At most 64 vector reads are in flight.
3. A separate checksum sidecar verifies selected pages without requiring the
   entire cell. Construction verifies all original cell checksums once, binds
   to the exact immutable source and never rewrites it. **Unread pages are not
   checked during a sparse query.** Dense fallback also retains the original
   whole-cell checksum. Every byte used for scoring is checked.

Candidate order, scoring expressions, the 4,000-assignment prefix pool, 512-bit
refinement and 400-document exact rerank remain identical. The public dense
entry point remains available; the paged path is explicit and optional.
Late suffix/rerank IO failures also now retain a negative error return instead
of accidentally inheriting a preceding stage's successful zero return.

## Protocol and results

The source is the preceding [categorical study](cascade-categories-113m-20261119.md):
the same 200,000-cell index, float16 base, 256-bit prefix and three synthetic
single-valued fields with cardinalities 2/100/10,000. These hash-derived fields
model selectivity; they are not real MS MARCO attributes or correlated tenants.
Filtered GT was already computed exhaustively over the full corpus. No index
copy, rebuild, GT recomputation or probe recalibration was performed here.

A 16-query pilot compares all three implementations. Confirmation repeats the
same **64 historical validation queries twice** per implementation, in order
baseline/dense/paged/paged/dense/baseline for each filter; the unfiltered control
uses baseline/dense/dense/baseline. That is **2,176 confirmation searches and
1,408 exact optimized-versus-baseline comparisons**. This is a speed and
non-regression experiment on reused queries, not a new independent quality
holdout. In particular, the preceding study's post-validation probe choices
remain post-validation choices; no new claim of automatic calibration is made.

CPU17, one thread, pool4,000 and 400 reranks are fixed explicitly. Vector IO is
O_DIRECT; metadata payload IO is buffered and asynchronous. File-cache eviction,
opening, sidecar loading, provenance checks and returned-predicate verification
are outside query timing. Device caches are not flushed. Final libraries have
diagnostic stage profiling disabled. Both passes, including outliers, are kept.

All latencies below pool 128 measurements per row, representing 64 distinct
queries. MB are decimal; physical reads are `/proc/self/io` bytes, not SSD-internal
commands. “Dense” includes the faster decoder/plan/count; “paged” adds the new
IO schedule and optional selected-page reads.

| Predicate | Probes | Recall@10, all variants | Baseline p50 | Dense p50 | Paged p50 | Paged p95 | Median reduction |
|---|---:|---:|---:|---:|---:|---:|---:|
| Equality, ~50% | 3,072 | 96.5625% | 130.90 ms | 106.15 ms | **95.31 ms** | 102.91 ms | 27.2% |
| Equality, ~1% | 3,072 | 97.1875% | 110.27 ms | 105.54 ms | **98.53 ms** | 104.80 ms | 10.6% |
| Equality, ~0.01% | 1,536 | 96.7188% | 74.54 ms | 70.69 ms | **38.02 ms** | 39.59 ms | 49.0% |
| IN, ~2% | 3,072 | 96.7188% | 119.09 ms | 104.62 ms | **96.79 ms** | 103.92 ms | 18.7% |
| AND, ~0.5% | 3,072 | 95.9375% | 149.23 ms | 118.56 ms | **112.79 ms** | 119.48 ms | 24.4% |

| Predicate | Physical MB, baseline → paged | Prefix MB, baseline → paged | Prefix read requests, baseline → paged |
|---|---:|---:|---:|
| Equality, ~50% | 176.70 → 176.70 | 153.37 → 153.37 | 3,072 → 3,072 |
| Equality, ~1% | 193.55 → 192.71 | 160.07 → 159.23 | 3,072 → 3,076.9 |
| Equality, ~0.01% | 153.91 → 29.62 | 131.76 → 7.47 | 1,536 → 1,696.0 |
| IN, ~2% | 189.14 → 189.10 | 156.35 → 156.31 | 3,072 → 3,072 |
| AND, ~0.5% | 205.81 → 192.60 | 160.07 → 146.87 | 3,072 → 3,124.0 |

The rare filter reduces physical bytes by **80.8%**, although the number of
prefix read requests increases by about 10%. Broad filters barely save bytes;
their gains come primarily from less decoding work and the changed IO schedule.
The paged implementation also performs extra planning and checksum work, so
its wall-time improvement is not a pure CPU optimization. Devices with different
IOPS/bandwidth tradeoffs may favor a different sparse threshold or the dense path.

The unfiltered control is **44.04 → 43.02 ms median**, with p95 **49.73 → 49.25
ms**, identical physical bytes, IDs, scores and candidate counts. This small
difference is not attributed to the categorical optimization. Its recall on
this 64-query subset is **94.21875% in both libraries**, as in the earlier study;
the historical 95.92% figure used a different, 600-query panel.

## Timing variability and diagnostic profile

The pilot is retained without exclusions: AND medians were unusually high at
337.88/238.52/233.87 ms, and IN paged p95 reached 215.10 ms. Confirmation restored
the usual range, but the final baseline AND pass again had large IO tails:
the pooled baseline AND p95 is **317.38 ms**. Its pooled median remains 149.23 ms.
We do not attribute the full p95 gap to the algorithm. Other baseline p95s were
144.33/117.67/79.04/135.20 ms for equality50%/1%/0.01%/IN respectively.

Service/process snapshots bracket every confirmation run. A one-second monitor
also records process CPU/read/write deltas, IO pressure and NVMe temperature
during the runs. It is an observation of accessible processes, not an exclusive
machine reservation. No competing heavy Fission benchmark was observed; the
desktop remained active. NVMe temperature samples ranged **47.85–54.85 °C**.
The cause of the intermittent IO tails has not been established.

A separate eight-query-per-case diagnostic profile separates wall time from
thread CPU. On AND, mean decode time fell **29.28 → 3.25 ms**, while metadata
submit/wait remained about **56 ms**. On the 50% predicate, decode fell
22.68 → 1.13 ms. These instrumented pilot numbers explain where work was removed;
they are not pooled into the final latency table. The original profile patch
and its reconstruction provenance are archived; only the final uninstrumented
binary was rebuilt and verified byte-identical to the measured binary.

## Memory and preparation

| Measurement | Observed value |
|---|---:|
| Three category directories, all open | 19,361,944 bytes |
| Additional prefix-page directory | 16,653,368 bytes |
| Additional prefix-page file | 16,653,352 bytes |
| Query-end RSS, largest paged run | 328,818,688 bytes |
| Process peak RSS, opening included, all confirmation runs | 508,284,928 bytes |
| Cgroup peak, opening/cache included, all confirmation runs | 490,852,352 bytes |
| Cgroup current at query end, largest paged run | 337,272,832 bytes |
| Enforced total limit / swap | 999,997,440 bytes / 0 |

Cgroup totals include cache charged to the group; shared pages can be charged
elsewhere, so they may be below RSS. Query-end RSS is a sampled endpoint, while
process/cgroup peaks include the temporary opening allocations. No result relies
only on a nominal cache allocation to claim the memory limit.

Building the sidecar read **8,526,471,168 bytes** once in **25.66 s**, with a
505.84 MB process peak and 488.46 MB charged cgroup peak. Reopening it took about
16 ms. During confirmation, opening the cascade took 175–214 ms, opening all
columns 45–56 ms, and loading the optional page directory 16.5–17.2 ms. These
are preparation costs, excluded from per-query latency. No OOM or swap occurred
in construction or confirmation.

## Verification and reproduction

**335 tests passed, one intentional format-specific skip** in the combined nine
relevant suites. They cover packed widths1–20, independent scalar oracles,
IN/AND/missing values, invalid codes, prefix boundary records, dense fallback,
more than64 page requests, alternating buffers, zero matches, source immutability,
stale/corrupt sidecars, errors with another batch in flight, and late suffix/base
truncation. The latter regressions cover dense/paged paths, suffix modes0/2 and
both256/512-bit prefix formats.

The verifier requires exact IDs/scores, scored counts, suffix IO and rerank IO
for each query. Only paged variants may change prefix IO; repeated same-variant
runs must also repeat prefix counters. Internal candidate identities are not
exported by this ABI: exact scored counts plus identical final IDs/scores are
checked, rather than claiming an unavailable internal-list digest.

- [Verified confirmation results](cascade-category-speed-113m-20261119/validation-summary.json)
- [Independent audit, 18,289 checks](cascade-category-speed-113m-20261119/independent-audit.json)
- [Frozen ABCCBA plan](cascade-category-speed-113m-20261119/validation-plan.json)
- [Complete pilot, including slow tails](cascade-category-speed-113m-20261119/pilot-summary.json)
- [Sidecar construction and memory](cascade-category-speed-113m-20261119/prefix-pages.bin.json)
- [Compiler command and source hashes](cascade-category-speed-113m-20261119/build-manifest.json)
- [API contract](../../experiments/residual_cascade/README.md#cell-aligned-categorical-metadata)
- [Measurement controller](../../experiments/residual_cascade/measure_category_speed.py)

The adjacent artifact directory retains all raw query rows compressed, per-run
resource reports, monitor logs, plans, diagnostics and test log. Ground truth is
the unchanged preceding study's archived artifact, referenced by SHA256 in every
run. Large source data and the new optional page directory remain under
`/home/chatelet/fission-cascade-category-speed-20261119` and the source paths in
its manifests. Source/vector/metadata snapshots were verified unchanged.
