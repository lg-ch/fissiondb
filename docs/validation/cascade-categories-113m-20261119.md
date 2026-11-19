# Categorical metadata in the 113.5M static cascade

The 256→512-bit cascade now filters single-valued categories **before its first
candidate pool**, using compressed columns aligned to cell slots. On the existing
113,520,750-vector MS MARCO snapshot, three simultaneously open fields require
**19.36 MB of resident directories**. Maximum observed query-end RSS is **313.18
MB**, with **507.63 MB peak RSS including opening**. Every build/search process
ran under a decimal **1 GB total cgroup limit with no swap**, without OOM.

The memory objective is met for this measured immutable configuration. This is
not a claim that the public live API already uses the cascade, nor that arbitrary
metadata schemas, dimensions, concurrent queries or live ingestion fit this budget.

## Implementation

- `static_categories.inc` adapts the existing live categorical column codec to
  the immutable cascade. A separate sidecar binds to the exact index fingerprint.
  Original vectors, prefix/suffix files, anchors and cell membership are unchanged.
- Each field keeps 32 bytes/cell and 16 bytes/category, plus a small handle, in
  RAM. Packed values and category→cell postings remain on NVMe. There is no
  resident per-document metadata array.
- Routing chooses eligible cells. Exact slot masks are applied **before admission
  into the 4,000-assignment prefix pool**, then the original 512-bit refinement
  and 400-document exact rerank proceed. IDs can remain in suffix records.
- Equality, IN and AND are supported; missing values use UINT32_MAX. Empty/unknown
  predicates return no matches. Up to eight fields, 65,536 requested values and
  cardinality 1,000,000 per field are supported by this interface.
- Contiguous prefix IO, O_DIRECT, QD64 and vector IO/scoring overlap are retained.
  Metadata uses a separate bounded asynchronous buffered queue. Whole prefix
  cells are still read, including slots excluded by the mask. This can leave
  substantial IO even for selective predicates.
- Construction publishes exclusively and atomically, validates checksums and
  refuses overwrite. Input mappings exist during construction only. Category
  handles close before their parent index; one index handle serves one caller.

## Protocol

GB10, one search thread on CPU17, existing 200,000-cell static index and float16
base, 256-bit prefix, pool4,000 and 400 reranks. Three synthetic fields with
cardinalities 2/100/10,000 are deterministic independent hashes of document IDs.
They model filter selectivity, not real MS MARCO metadata or correlated tenants.
All three columns remain open during every new-library measurement, including
unfiltered searches.

GT independently scans **all 113,520,750 vectors** for 80 real query-to-document
queries and five predicates, using FP32 cuBLAS PEDANTIC with TF32 disabled.
Maximum sampled discrepancy against float64 cosine is **4.19e-7**. GT generation
took **690.99 s** in a separate 8 GB cgroup; it is not part of the 1 GB retrieval
claim. The unfiltered GT comes from the historical exact workload. These are
reused historical queries, not a newly unseen corpus.

The first 16 calibration queries screen 1,536/3,072/6,144 probes. The smallest
budget reaching 97% calibration recall is frozen before running the 64 validation
queries. Initial validation uses forward/reverse configuration order and frozen
old/new unfiltered controls: **896 searches**. Three cases miss 95% on validation;
an explicitly **post-validation sensitivity test** then evaluates 3,072 probes
on those same 64 queries, adding **384 searches**. These follow-ups are not a new
held-out validation. No failed initial result is removed.

Code/vector/column file-cache eviction uses POSIX_FADV_DONTNEED outside query
timing. Device caches are not flushed. Opening, metadata loading, eviction and
post-query predicate checks are excluded from the latency. Predicate checks
read only returned IDs from the raw import files; the C search never needs those
raw document columns. No other heavy Fission benchmark was observed at the
run boundaries; controllers serialize this study's measurements.

## Results

Each row pools two passes of the same 64 validation queries. Recall is a mean,
not a per-query guarantee; some individual recalls remain 0.3–0.5. Physical MB
come from `/proc/self/io`; they are not SSD-internal command counts.

| Predicate | Approx. matching fraction | Probes | Recall@10 | Median / p95 | Physical MB/query |
|---|---:|---:|---:|---:|---:|
| Equality, 2 values | 50% | 1,536 | **94.8438%** | 76.26 / 84.95 ms | 95.58 |
| Equality, 100 values | 1% | 1,536 | **94.8438%** | 69.90 / 75.83 ms | 106.65 |
| Equality, 10,000 values | 0.01% | 1,536 | 96.7188% | 74.02 / 80.01 ms | 153.91 |
| IN, two values out of 100 | 2% | 1,536 | **94.8438%** | 74.76 / 83.08 ms | 104.22 |
| AND, 2-value and 100-value fields | 0.5% | 3,072 | 95.9375% | 147.38 / 159.62 ms | 205.81 |
| Equality, 2 values — post-validation | 50% | 3,072 | 96.5625% | 131.11 / 146.71 ms | 176.70 |
| Equality, 100 values — post-validation | 1% | 3,072 | 97.1875% | 112.62 / 126.21 ms | 193.55 |
| IN, two values out of 100 — post-validation | 2% | 3,072 | 96.7188% | 123.56 / 142.16 ms | 189.14 |

There are measured configurations above 95% mean recall for all five predicates,
but their medians range **74–147 ms**, rather than all staying below 100 ms.
The 16-query calibration panel was too optimistic for three predicates. Larger
independent validation is needed before making these defaults automatic.

Very selective filters need not read fewer bytes: eligibility changes which
cells are selected, their sizes differ, and whole prefix cells are still read.
Candidate scoring does decrease: the 0.01% predicate scores about 1,727
assignments/query, versus 1.85M without filters, but still reads 153.91 physical
MB/query. Page-level reads of matching slots are not implemented here.

On the calibration panel, forcing O_DIRECT metadata payloads preserves **80/80
outputs exactly**, without a convincing latency improvement. Buffered asynchronous
metadata remains selected. Postings remain buffered in both modes.

## Unfiltered non-regression

| Library | Recall on these 64 queries | Median | p95 | Physical MB/query |
|---|---:|---:|---:|---:|
| Frozen preceding cascade | 94.21875% | 44.36 ms | 50.25 ms | 78.90 |
| New cascade, all three columns open, no predicate | 94.21875% | 44.12 ms | 50.38 ms | 78.90 |

All **128 new-library outputs** exactly match the frozen controls: ranked IDs,
scores and algorithmic counters. The same 64 queries also match both archived
113M passes at pool4,000. Their 94.22% recall differs from the earlier 95.92%
because that figure averaged 600 queries. This is not a quality regression.
The small timing difference is not presented as a speed improvement.

## Memory, disk and preparation

All MB below are decimal. The actual page-rounded cgroup ceiling is
**999,997,440 bytes**, with zero swap, zero OOM and zero OOM kills.

| Measurement | Observed maximum |
|---|---:|
| Three resident category directories | 19,361,944 bytes |
| Process RSS at query-phase end | 313,176,064 bytes |
| Process peak RSS including opening | 507,629,568 bytes |
| Charged cgroup peak, including opening/cache | 490,164,224 bytes |
| Charged cgroup at query-phase end | 319,148,032 bytes |
| Column construction peak RSS | 936,218,624 bytes |
| Column construction charged cgroup peak | 999,997,440 bytes |

Cgroup values include cache charged to that group, not all shared cache on the
machine. Shared pages may be charged elsewhere, so a cgroup total can be below
RSS. The memory objective is supported by both process measurements and the
enforced total limit; it is not inferred solely from directory allocation sizes.
Construction reaches the ceiling through reclaimable mappings/cache; this is
separate from the much lower search footprint. The initial temporary metadata
duplication during cascade opening remains part of the reported RSS peak.

| Cardinality | Resident directory | Column on NVMe | Conversion time |
|---:|---:|---:|---:|
| 2 | 6,400,136 bytes | 37,860,966 bytes | 19.05 s |
| 100 | 6,401,704 bytes | 209,138,835 bytes | 25.20 s |
| 10,000 | 6,560,104 bytes | 655,347,315 bytes | 34.80 s |
| Total | **19.36 MB** | **902.35 MB** | **79.05 s** |

These times build metadata over existing cells, not the vector index. The three
raw import columns occupy another **1.362 GB** retained for reproducibility and
the independent predicate checker; they are not required by C retrieval. No
copy of the 232.49 GB vector base or the cascade files was made.

## Verification and remaining scope

**118 targeted tests passed, one intentional format-specific skip**, across the
static cascade, category codec, IO, exhaustive GT and result verifier suites.
They cover exact filtered cosine, IN/AND/missing/rare values, filtering before a
small heap, eligible-cell routing, old/new unfiltered identity, buffered/direct
parity, invalid inputs, stale/corrupt files, exclusive publication and failures
with a following IO batch already in flight. An end-to-end tiny CLI smoke also
passed in 1 GB cgroups against independent float64 GT and the frozen library.

An independent audit checked all **1,280 confirmation/sensitivity searches**,
recomputed recall, verified every returned predicate from the raw value files,
checked repeated IDs/scores/counters, resource limits, and unchanged file
identities and frozen hashes. No violations were found.

This is an integration into the **static cascade adapter**, not the public live
engine. Public API wiring, snapshot-consistent live fission/metadata publication,
dates/ranges, text/payload storage, multiple simultaneous callers, and broader
geometry/hardware validation remain separate work. The existing live categorical
implementation is not silently merged or represented as validated by this study.

- [Combined verified results](cascade-categories-113m-20261119/combined-summary.json)
- [Original validation, including the below-target cases](cascade-categories-113m-20261119/summary.json)
- [Frozen confirmation plan](cascade-categories-113m-20261119/confirmation-plan.json)
- [Explicit post-validation sensitivity plan](cascade-categories-113m-20261119/sensitivity-plan.json)
- [Exhaustive GT protocol](cascade-categories-113m-20261119/truth.json)
- [Native sidecar implementation](../../experiments/residual_cascade/static_categories.inc)
- [Reproduction and API contract](../../experiments/residual_cascade/README.md#cell-aligned-categorical-metadata)

Compressed raw query rows, GT, manifests, logs and resource snapshots are retained
in the adjacent artifact directory. Large runtime data remains in
`/home/chatelet/fission-cascade-categories-113m-20261119`.
