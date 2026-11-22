# Dates and exact ordered filters on the 113.5M static cascade

The immutable cascade adapter now supports exact **int64**, finite **float64**
and **UTC timestamp** predicates: `<`, `<=`, `>`, `>=`, equality and intervals.
Up to eight category and ordered-field clauses can be combined with AND. Exact
slot masks are applied **before the first candidate heap**, retaining the
contiguous/O_DIRECT vector path and optional selected-page reader. No separate
database is required.

On **113,520,750 vectors**, the six tested predicates achieve **95.47–98.13%
recall@10**, with paged median latency **113.97–231.33 ms**. Maximum observed
query-end RSS is **340.60 MB** and total cgroup peak is **526.19 MB**, including
charged file cache. The rarest date predicate has a **539.23 ms p95**: the
memory goal is met, but this version does not establish uniformly low latency
for narrow ranges.

This is implemented in the **static adapter**, not yet the public/live collection
API. A handle still owns shared IO buffers and must execute one query at a time.
The experiment does not validate live metadata updates or concurrent readers
sharing a handle.

## Semantics and storage

Dates use signed UTC microseconds. Text/datetime bounds must carry a timezone;
conversion uses integer arithmetic, preserving pre-epoch values. There is no
float conversion of dates or int64 values and no endpoint increment/decrement
that could overflow. Strict bounds remain strict at `INT64_MIN`/`INT64_MAX`.
Naive timestamps, excessive fractional precision, non-finite present floats,
wrong field types and lossy integer-to-float64 bounds are rejected. Signed zeros
compare equally. Missing values never satisfy comparisons. An empty condition
means any present value; a reversed interval matches nothing.

Each column retains a **48-byte directory per cell** in RAM. Payloads contain
presence bits and exact 64-bit sortable keys in original assignment order.
Per-cell min/max rejects impossible cells before routing. Other cells receive
exact slot masks from disk. Min/max is conservative: overlapping bounds do not
prove that a cell contains a matching value. This matters for rare predicates
distributed across the corpus.

On this 200,000-cell index, each numeric/date directory occupies **9,600,096
bytes**, and each column occupies **1,854,067,672 bytes** on disk. The index has
226,926,994 assignments for 113,520,750 distinct documents, explaining why a
column is larger than its raw eight-byte-per-document source. Every run opens
both ordered columns plus the existing category2 column; paged runs also open
the existing 16.65 MB page-checksum directory. Payload/mask buffers remain
bounded by batch size. RAM scales with cells and open fields, so the measured
budget is not a guarantee for an arbitrary schema.

## Data and protocol

The vector source is the unchanged MS MARCO **113,520,750 × 1024** float16 corpus
and existing 200,000-cell, 256-bit-prefix/512-bit-refinement cascade. No vector
copy, reindexing or cell reassignment was performed.

Dates and prices are **synthetic metadata**, not real MS MARCO attributes. Dates
come from the preceding 10,000-category field, one day per value from 2000-01-01;
an independent deterministic hash marks approximately 1% missing. Prices derive
from the 100-category field in exactly representable quarter-unit increments.
The existing category2 field supplies the mixed predicate. These distributions
test selectivity, not realistic date/vector correlation or high cardinality.

Filtered top-10 ground truth was recomputed exhaustively over the entire corpus
for six predicates and all 80 historical queries. FP32 cuBLAS PEDANTIC math
disables TF32; the maximum sampled difference from float64 cosine is
**4.19e-7**. The complete scan took **791.66 s**. Its separate **8 GB** cgroup
peaked at **1.779 GB**; that preparation cost is not part of the 1 GB search
claim. The inherited reranker scores raw float16 vectors against normalized
queries, while GT renormalizes float16 rows for cosine; tiny norm-rounding
differences remain possible and are not introduced by the metadata layer.

Probe budgets are chosen on **16 calibration queries**, testing
3,072/6,144/12,288/24,576 until mean recall reaches 98%. Choices are frozen before
the **64 validation queries** are measured in dense/paged/paged/dense order.
No validation query or low-recall result is removed. This reused historical
panel is not a new independent holdout or proof of universal auto-calibration.

All searches use CPU17 on GB10, one thread, a 4,000-assignment prefix pool,
400 exact reranks, a **1 GB total cgroup limit and zero swap**. Vector reads use
O_DIRECT, metadata reads use the bounded buffered asynchronous path. Opening,
page-directory loading, file-cache eviction, predicate encoding and returned
metadata verification are outside native search timing. Device caches are not
flushed. Process/service snapshots and interval CPU/IO samples document observed
machine activity; they are not an exclusive machine reservation.

## Construction

Dates built in **46.09 s**, prices in **44.11 s**, on one core under the same
1 GB limit. Peak RSS was **528.10 MB**. Total charged cgroup memory reached
**999,997,440 bytes**, including file cache, with memory reclamation but no OOM
or swap. The approximately 528 MB process peak must not be mistaken for total
build memory.

The initial raw import was deliberately stopped after heavy cache thrashing:
the partially written date column was about 193 MB while process counters had
already recorded **11.80 GB** of physical reads. Its partial output and diagnostic
report were preserved. That attempt is not reported as a completed build.

The corrected builder first creates a temporary exact dictionary and a file-backed
uint16 ordinal map when there are at most **65,535 distinct present values** and
the map fits **256 MiB** (at most 134,217,728 documents). The temporary file is
unlinked immediately; final cells still contain full 64-bit values. Unit tests
compare raw and dictionary output byte for byte. Larger/high-cardinality fields
fall back to the bounded raw importer, whose random reads can be much slower.
This experiment therefore does not establish the same build throughput at 400M
documents or with unique timestamps.

## Measurements and validation

Each table row pools 128 measurements from two passes over 64 distinct queries.
Recall is identical for dense and paged readers. MB are decimal. Selectivity is
approximate and varies with the query's bounds.

| Predicate | Selectivity | Probes | Recall@10 | Dense p50 | Paged p50 | Paged p95 |
|---|---:|---:|---:|---:|---:|---:|
| Date `>=` bound | ~50% | 3,072 | 97.031% | 130.65 ms | **122.91 ms** | 134.26 ms |
| Date `[start, end)` | ~1% | 3,072 | 95.469% | 121.23 ms | **113.97 ms** | 124.08 ms |
| Strict date interval | ~0.01% | 12,288 | 96.563% | 376.65 ms | **225.46 ms** | **539.23 ms** |
| Price `<` bound | ~50% | 3,072 | 96.719% | 131.51 ms | **126.02 ms** | 136.57 ms |
| Category AND date interval | ~0.5% | 6,144 | 98.125% | 245.52 ms | **231.33 ms** | 250.16 ms |
| Date interval AND price `<` | ~1% | 3,072 | 95.938% | 163.78 ms | **155.16 ms** | 168.04 ms |

All **1,536 validation searches** are retained. Across **768 paged-to-dense
comparisons**, returned ranked IDs, float scores, scored-candidate counts,
suffix IO and rerank IO are exactly equal. Repeated runs additionally preserve
prefix IO counters. Internal candidate identities are not exported by this ABI;
the check covers exposed counts and final outputs, not an internal-list digest.
Every returned document is also checked against the raw metadata predicates.

The rare predicate exposes the limitation of min/max routing on uncorrelated
values. It reads **128.04 MB of numeric metadata per query**. Selected-page
reads reduce its prefix bytes **592.36 → 6.73 MB** and total physical reads
**781.46 → 195.83 MB**, producing a **40.1% median reduction**. However, its
p95 is **worse** than dense (**457.52 → 539.23 ms**). The first paged pass had
549.05 ms p95; the second had 251.24 ms. No outlier was excluded, and the cause
of these latency tails has not been established. A more precise cell-level range
index would be needed to avoid reading metadata for so many empty matches.

Other predicates gain only **4.2–6.0%** in median latency. Physical reads remain
approximately 211 MB for date/price half-space filters, 215 MB for the date
interval, 403 MB for category/date and 261 MB for two ranges. This is not a claim
that general numeric filters are as fast as exact categorical postings.

| Search memory/preparation | Observed value |
|---|---:|
| Two ordered-field directories | 19,200,192 bytes |
| Maximum query-end RSS | 340,598,784 bytes |
| Process peak RSS, opening included | 510,107,648 bytes |
| Total cgroup peak, cache included | 526,192,640 bytes |
| Maximum query-end cgroup current | 512,950,272 bytes |
| Enforced cgroup ceiling / swap | 999,997,440 bytes / 0 |
| Cascade opening | 159–210 ms |
| Metadata opening, all three columns | 53–129 ms |
| Optional page-directory opening | 15.9–16.9 ms |

Opening is a one-time cost outside query latency. Cgroup memory includes cache
charged to the group; shared pages may be charged elsewhere, so cgroup values
can be below RSS. No OOM or swap occurred in the completed build or search runs.

## Existing-search controls

A separate ABBA comparison runs the preceding optimized library against this
library on the same original categorical study, with **512 searches**. The
unfiltered control uses 1,536 probes without a page sidecar; the category AND
control uses 3,072 probes and the same paged reader in **both** libraries.
Pool4,000, rerank400, CPU17 and the 1 GB/no-swap limit remain fixed.

| Existing query | Recall, both libraries | Old → new p50 | Old → new p95 |
|---|---:|---:|---:|
| Unfiltered | 94.219% | 43.77 → 43.45 ms | 49.56 → 49.72 ms |
| Category AND | 95.938% | 116.73 → 119.16 ms | 124.44 → 127.55 ms |

All ranked IDs, scores, candidate counts and logical IO counters, including
prefix reads/bytes, are identical in the **256 new-to-old comparisons**. The
unfiltered timing is stable; category AND is **2.08% slower in this measurement**.
That small difference is retained rather than declaring zero latency overhead.
The unfiltered recall is the same as the preceding study on these 64 queries;
it must not be substituted for its historical larger-panel recall.

No competing heavy benchmark or second large reader was observed in the ranges
monitor. There were background desktop writes. NVMe temperature ranged
**50.85–56.85 °C**. This observation does not explain away the rare-filter tails.

## Verification and reproduction

**580 tests pass, with one intentional format-specific skip**, across the 13
relevant suites in 78.33 s. The skip concerns a first-stage ablation available
only for the 512-bit format, not a missing date/range test. An independent audit
passes **22,534 checks** over GT, construction, provenance, measured searches,
non-regression controls and observed machine activity.
The native library rebuilt from the final sources is **byte-identical** to the
measured library (SHA256 in the build manifest). Tests cover exact boundaries,
timestamps/timezones, missingness, finite float extremes, type mismatch errors,
corruption and IO failures, raw/dictionary import identity, old categorical
paths and the measurement/oracle protocol. A complete small CLI smoke also
executes preparation, exhaustive GT, build, dense/paged ABBA and verification;
its 256 searches have recall1.0. It is an integration check, not a latency result.

- [Range confirmation results](cascade-ranges-113m-20261122/summary.json)
- [Independent audit](cascade-ranges-113m-20261122/independent-audit.json)
- [Complete test log](cascade-ranges-113m-20261122/tests.log)
- [Pre-validation probe choices](cascade-ranges-113m-20261122/choices-before-validation.json)
- [Frozen measurement plan](cascade-ranges-113m-20261122/measurement-plan.json)
- [Exhaustive GT report](cascade-ranges-113m-20261122/truth.json)
- [Build and memory evidence](cascade-ranges-113m-20261122/columns/build.json)
- [Preserved aborted raw-build diagnostics](cascade-ranges-113m-20261122/history/raw-build-stopped.json)
- [Old-library non-regression controls](cascade-ranges-113m-20261122/regression-abba/summary.json)
- [Compiler, dependencies and binary identity](cascade-ranges-113m-20261122/build-manifest.json)
- [API semantics and example](../../experiments/residual_cascade/README.md#dates-and-ordered-scalar-comparisons)
- [Measurement controller](../../experiments/residual_cascade/measure_ranges.py)

The adjacent artifact directory preserves pilot/validation reports, all raw
query rows compressed, timing outliers, monitor logs, GT, source manifests and
test evidence. Large columns remain in
`/home/chatelet/fission-cascade-ranges-113m-20261122`; the original vector and
categorical studies remain unchanged. The API supports ordered comparisons,
but live integration and a more selective numeric routing index remain
separate work.
