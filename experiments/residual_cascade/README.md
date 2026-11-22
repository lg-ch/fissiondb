# Residual cascade experiment

First study, measured on the 10M/768d GB10 fixture: **256 bits, pool 4,000, 1,536 cells,
400 reranks** gives 35.97 ms median and 96.7578% recall versus 59.32 ms and 96.9531%
for the current scan, with 77.70 MB versus 149.38 MB read. Pool 8,000 gives 42.74 ms
and 96.9336% recall. These are two repeats of 512 queries, including 448 held-out
queries. [Full results and limitations](../../docs/validation/retrieval-cascade-10m-20261114.md).
The [follow-up study](../../docs/validation/cascade-depth-10m-20261114.md)
extends this to 384 and 512 bits and improves IO scheduling. On the same original
files, the 256-bit / 8k median falls from 47.35 to 41.09 ms, with identical
results and bytes read. Newly written files perform differently even when
byte-identical: do not attribute that effect to the algorithm or compare
latencies across studies without a concurrent reference. The follow-up reuses
the previous study's queries, so its revalidation set is not newly unseen.
The prototype is not integrated into production ingestion or search.

This prototype tests whether fewer disk bytes can be read while preserving the
recall of the existing exhaustive cell route. It retains the same anchor route,
the existing 512-bit residual codes and their coefficients, and the exact rerank.
The split representation also uses an immutable specialized search path, with
different checksum granularity and deferred ID/offset retrieval. It omits native
live-version, deletion and override checks. Its speedup over production is not
an isolated measurement of candidate selection. It is an experiment, with no
recall or latency guarantee.

The source collection is opened read-only and locked against ingestion. Building
writes a new directory and never replaces or modifies source cells. Querying
uses `O_DIRECT` for experiment files and the source vector log. Build and query
are separate processes so build allocations are not included in search RSS.

## Layout and scoring

The prefix size is selected at compile time and recorded in the file format:

| Prefix bits | First-stage bytes | Secondary bytes | Secondary sign bits |
| --- | ---: | ---: | ---: |
| 128 | 20 | 64 | 384 |
| 256 | 36 | 48 | 256 |
| 384 | 52 | 32 | 128 |
| 512 | 68 | 16 | 0 |

The first-stage record contains stored float16 beta/gain and the original prefix
sign bits. Its secondary record contains the source-vector offset, document ID,
remaining sign bits, and four reserved bytes. IDs and offsets are therefore read
only for shortlisted assignments.
Records stay contiguous within each cell; metadata identifies the two extents.
There are no new vectors, new cells, or new residual quantization during this
conversion.

For the existing two-assignment 10M collection, payload storage is therefore
20M × 84 = 1.68 GB for every format, plus per-cell alignment and metadata. This does not
include the original exact-vector log, which is reused for the final rerank.

For query `q`, anchor `a`, rotated query/anchor `qr, ar`, and original signs `s`,
the first stage estimates the full score as:

```
qa = dot(q, a)
w = qr[:512] - qa * ar[:512]
score_prefix = beta * qa + (512 / bits) * gain512 * dot(w[:bits], s[:bits])
score512 = beta * qa + gain512 * dot(w, s)
```

The implementation uses the existing quantized query weights and their scale.
Multiplication by four for 128 bits, or two for 256 bits, compensates for retaining
one quarter or one half of the terms; 384 bits uses 4/3. It
is a statistical estimator under coordinate exchangeability; the fixed prefix
of a fixed seeded rotation is not an unbiased estimator for every individual
query or document. In particular, a larger pool may recover candidates lost
by that estimate, but finite pool sizes do not guarantee identical recall.
At 512 bits the first stage already uses the full residual score. In this
two-assignment fixture, a pool of at least twice the rerank count retains enough
assignments for that many distinct documents, without prefix-score approximation.

`--prefix-scale` overrides that multiplier at query time, without rebuilding.
For example, compare `--bits 128 --prefix-scale 2` and `--prefix-scale 3` with
the default factor 4. These smaller factors reduce the contribution of the
noisier prefix estimate relative to the anchor term. They may improve or worsen
the shortlist and must be measured; the full 512-bit scorer and exact rerank
remain unchanged. The driver records the effective multiplier in each query
row and summary, including the default `512 / bits`. Accepted factors are finite
and nonnegative.

Search scans the same requested cells as the reference route. It keeps a pool
of 2,000, 4,000, 8,000, or 16,000 first-stage assignment records, fetches their
remaining bits, and recalculates the original 512-bit score. It then chooses
400 distinct documents for exact reranking. Pool sizes count assignments, so
two assignments of a document can consume two pool positions.

Secondary retrieval can amplify reads: a 48- or 64-byte record needs an aligned
disk read, and scattered candidates may span many pages. A 4 KiB page holds
exactly 64 records in the 128-bit variant. In the 256-bit variant, 48-byte records
can straddle page boundaries, so both pages are fetched and the record is
reconstructed. Requests for the same page are deduplicated. Report actual
submitted bytes and `/proc/self/io` bytes, not just secondary record size × pool. A bandwidth saving
in the first stage can be lost to secondary reads or additional IOPS. This is
precisely what the experiment must measure.

## Running

Use a new output directory on the benchmark disk, wait until other heavy jobs
finish, and use the same CPU, query set, probes, and rerank count for both modes.
The driver does not start benchmarks automatically.

```sh
python3 experiments/residual_cascade/run.py build --output /path/to/new-cascade
python3 experiments/residual_cascade/run.py query --output /path/to/new-cascade --mode reference --name reference --cpu 17 --count 64 --probes 1536 1024
python3 experiments/residual_cascade/run.py query --output /path/to/new-cascade --mode cascade --name cascade --cpu 17 --count 64 --probes 1536 1024 --pools 2000 4000 8000 16000 --reference-results /path/to/new-cascade/reference.jsonl
```

Use `--bits 256`, `--bits 384` or `--bits 512` on both build and query commands to
test another prefix in a separate output directory. The default is 128. A library reports its compiled
prefix length through `rc_bits()`; the driver checks it, and the C opener rejects
the opposite disk format. Older metadata version 1 and provenance without a
`bits` field mean the original 128-bit layout and remain readable by its new
128-bit library. Existing files are never rewritten to change their format.

`--source`, `--queries`, `--truth`, and `--library` override their defaults.
The default source is the existing 10M Qdrant checkpoint. `--cpu` must identify
an allowed CPU. Existing output directories are rejected at build time;
existing query result names are rejected instead of being overwritten.
Pools must contain at least twice the requested rerank count because assignment
records may contain the same document under two cells.

Each JSONL row records returned IDs and scores, exact-ground-truth recall,
latency, physical read bytes, and C stage counters. Optional reference
comparison records equal ranked IDs, equal ID sets, equal ranked scores, and
recall difference for the same query/probes/rerank tuple. Summary JSON includes
median/p95, mean stage timings and bytes, process RSS and cgroup memory before
and after opening, and checkpoint/library hashes. Opening time is reported
separately from query latency. Cgroup counters may include other processes in
the same cgroup, so controlled runs should use an isolated group.

Keep failures and partial outputs for diagnosis. A small pilot is a screening
test; confirmation requires a larger query set and repeat runs with alternating
reference/cascade order. Accept the cascade only after checking recall and exact
result differences, disk bytes, IOPS, latency, and memory together.

## IO scheduling and further experiments

The optimized query settings are `--suffix-io pipeline --max-run-pages 32
--gap-pages 0 --early-reject`. Adjacent requested suffix pages are coalesced into
extents, and IO for the next batch overlaps checksum validation and assembly of
the current batch. The existing two 8 MiB buffers are reused. With zero gaps,
the requested page set, bytes, full-score candidates and output remain unchanged.
Early rejection avoids copying candidates already below the prefix heap cutoff.
`coalesce` enables grouping without overlap; `baseline` retains the original IO
schedule. Increasing `--gap-pages` reads extra pages and must be measured.

For example, after building a separate 512-bit representation:

```sh
python3 experiments/residual_cascade/run.py query --output /path/to/cascade512 --bits 512 --mode cascade --name pipeline512 --cpu 17 --count 512 --probes 1536 --pools 800 --suffix-io pipeline --max-run-pages 32 --gap-pages 0 --early-reject
```

Two optional experiments are retained for reproducibility, not selected for the
fast-NVMe profile:

- `repack --parent /path/to/cascade256 --output /path/to/new-repack --bits 256
  --tile 128` groups paired records within each cell by prefix Hamming similarity.
  Source files remain immutable, and every record's bytes and cell membership are
  preserved. A tile larger than every cell produces an identical-copy control.
  The reordered files did not outperform that control in the follow-up study.
- `query ... --bonus-pool 32000` maintains a second prefix heap. Extra candidates
  are rescored only when their entire secondary record is already covered by
  primary-pool reads. This keeps suffix IO unchanged but increases CPU and memory
  costs; it was slower than simply increasing the primary pool on this NVMe.

Run the targeted tests with:

```sh
python3 -m pytest -q experiments/residual_cascade/test_*.py
```

They cover four formats, native full-pool equivalence, IO modes, page-boundary
assembly, checksums, immutable repacking and bonus-page-set invariants. The
benchmark report separately checks recall, per-ID scores and measured resource
use on the 10M fixture.

## Frozen static-index adapter

[113.5M measured results and fresh-copy control](../../docs/validation/cascade113m-20261117.md).

`static_cascade.c` and `static_run.py` support the legacy immutable 1024d/M2
layout used by the 113,520,750-document MS MARCO index. This is a distinct disk
format from the live-log experiment above. The adapter retains the production
global int8 anchor quantization, routes over every anchor including empty cells,
uses static residual normalization, and reranks from the shared float16 base.
It does not convert the base to a float32 log or choose new cells.

### Cell-aligned categorical metadata

[113.5M measurements, memory peaks and calibration limitations](../../docs/validation/cascade-categories-113m-20261119.md).
[Lossless decoder and selected-page latency comparison](../../docs/validation/cascade-category-speed-113m-20261119.md).

The static adapter also exposes `sc_category_build`, `sc_category_open`,
`sc_category_info`, `sc_category_close` and `sc_query_filtered`. A column imports
one little-endian uint32 category code per document; `UINT32_MAX` means missing.
The application supplies the string-to-code dictionary. Cardinality is at most
1,000,000, with up to eight fields and 65,536 requested values per query.
Values within one field are ORed (`IN`); fields are ANDed. Empty predicates and
unknown category codes match no documents. Missing values do not match a code.

The separate immutable column contains a 32-byte entry per cell and a 16-byte
entry per category in RAM, plus packed slot values and category-to-cell postings
on NVMe. There is no resident per-document value array. The builder temporarily
maps the raw input; this mapping is released before constructing postings and is
never retained by searches. Output publication cannot overwrite an existing
file. Checksums and a fingerprint bind the column to the exact cascade layout.
Columns built for a 256-bit cascade do not attach to its 512-bit control.

Search first selects the best eligible cells, then computes exact category masks
for their slot positions **before the first cascade candidate heap**. This works
without pulling document IDs out of every secondary record. Prefix cells remain
contiguous, read with O_DIRECT and the existing overlap. A separate bounded
metadata queue reads one batch of column payloads at a time. The original
`sc_query_filtered` entry point still reads whole prefix cells.
`FISSIONDB_CATEGORY_DIRECT=1`
enables direct payload reads; category-to-cell postings still use bounded
buffered reads. The default metadata payload path uses buffered asynchronous IO.

`ScCategoryStats` reports directory and scratch allocations, metadata read calls
and submitted bytes, eligible cells, decoded/matching assignments and metadata
time in nanoseconds. Decoded assignments are counted once per batch, rather than
once per field. `stage1_scored` counts only admitted eligible assignments.
Metadata time overlaps vector IO and is included in other phase timings; it is
not an additional additive stage. RSS and cgroup usage must be measured separately
and include all open fields, not merely those selected by the query.

Category handles must be closed before their parent index. An index owns its
query buffers/IO queue and supports one caller at a time. This adapter remains
immutable: it does not expose live insertion, fission, updates,
free text, multivalued categories or the production Python `where` API. The
existing live categorical engine is separate; no live compatibility is implied.

The decoder now expands common packed widths in groups and translates a
predicate to local palette ordinals once per cell. It preserves validation of
every encoded value, including slots rejected by another field. Setting
`FISSIONDB_CATEGORY_SCALAR=1` restores the scalar decoder for diagnostic
ablation; it does not revert the other plan/count optimizations.

An optional `sc_query_filtered_paged` entry point has the same arguments as
`sc_query_filtered`, followed by a `void *` prefix-page checksum handle. Build
that separate immutable file with `sc_prefix_pages_build(index, path)`, open it
with `sc_prefix_pages_open`, inspect its allocation with `sc_prefix_pages_info`
and close it with `sc_prefix_pages_close` before closing the index. The builder
reads the original prefix once, verifies all existing cell checksums and never
rewrites the source. It refuses an existing output and binds the new file to the
exact prefix inode/size/mtime and index fingerprint. This sidecar adds eight
bytes per 4 KiB prefix page in RAM and on disk; no per-document array is loaded.

The paged path prepares the next metadata batch while current prefix IO is in
flight. It retains two bounded slot masks. When matching records touch at most
one quarter of a cell's pages, it coalesces adjacent needed pages; otherwise it
keeps the cell's contiguous read. A record crossing a page boundary reads both
pages. Read pages are checksummed before scoring, while **unread pages are not
validated during that query**. Dense fallback additionally verifies the original
cell checksum. Slots and scoring order, candidate limits, suffix refinement and
exact rerank are unchanged. Vector reads remain O_DIRECT with at most 64 reads
in flight. More scattered requests can outweigh byte savings on other devices;
this optional path needs workload-specific measurement.

`build_prefix_pages.py` constructs the sidecar in a 1 GB no-swap cgroup.
`category_speed.py` compares frozen libraries without rebuilding the vectors or
GT. `measure_category_speed.py` runs calibration and then ABCCBA validation
(ABBA for the unfiltered control), freezing input hashes and recording interval
CPU/IO activity. Timings exclude opening, sidecar preload and file-cache eviction.
`SC_CATEGORY_PROFILE=1` enables diagnostic wall/thread-CPU stage counters via
`sc_category_profile`; final latency runs must use a build without that flag.

`category_truth.py` creates explicitly synthetic metadata independent of vector
similarity and computes exhaustive filtered GT from the original vectors. GPU
GT uses FP32 cuBLAS PEDANTIC without TF32, with a float64 spot check; its RAM
budget is separate from retrieval. `category_run.py` imports columns and runs
queries under a decimal 1 GB cgroup with zero swap. It separates opening and
cache eviction from timed search and checks returned predicates outside that
timer. `category_summary.py` verifies panels, truth and repeatability. Run
`--help` on these scripts for their arguments; existing outputs are protected.

```sh
python3 -m pytest -q experiments/residual_cascade/test_static_categories.py experiments/residual_cascade/test_category_truth.py
```

Filter selectivity can require more probes. Neither a fixed probe budget nor
compression guarantees 95% filtered recall or the unfiltered latency. Validation
must compare against the filtered top-10, not the unfiltered workload truth.

### Dates and ordered scalar comparisons

`static_ranges.inc` adds exact **int64**, finite **float64**, and **UTC timestamp**
columns to the same immutable adapter. `sc_query_where` intersects up to eight
combined category and range clauses before the prefix candidate heap, and can
use the same optional selected-page reader. No database or resident per-document
bitmap is used. All previous categorical entry points remain supported.

Each ordered field has a separate file: a 48-byte cell directory in RAM and
presence bits plus exact 64-bit values in original slot order on disk. Min/max
summaries reject impossible cells before routing; exact values produce slot
masks afterwards. These summaries are conservative: overlap does not prove that
a cell contains a matching value. Very narrow ranges may consequently need more
probes than category postings that identify eligible cells exactly.

The V1 scalar format stores full-width values without numeric quantization.
Missingness uses an independent bitmap, so `INT64_MIN`, `INT64_MAX`, signed
zero and subnormal finite floats remain valid values. Present NaN/infinities
are rejected on import, and missing values never satisfy a comparison.

Native entry points:

- `sc_range_build(index, values_path, validity_path_or_NULL, output_path, kind)`
  imports one little-endian eight-byte value per document. Kind1 is int64,
  kind2 IEEE float64, and kind3 a signed UTC microsecond timestamp. Optional
  validity has one byte per document, exactly0 or1; NULL means all present.
- `sc_range_open`, `sc_range_info`, `sc_range_close` manage the immutable column.
  The info array is `{N, K, kind, file_bytes, resident_bytes, direct_payload_IO}`.
  Build refuses overwrite, verifies source checksums and publishes exclusively.
- `ScRangePredicate` is `{void *column; uint64_t lower, upper; uint32_t flags,
  reserved;}`. Endpoints carry the original int64/f64 bit patterns. Flag1/2
  marks lower/upper present; flag4/8 makes that bound inclusive. No arithmetic
  increment/decrement of endpoints is used. Reversed or strictly equal bounds
  match nothing. Zero flags means any present value. Reserved must be zero.
- `sc_query_where(index, query, probes, pool, rerank, cat_columns, cat_values,
  cat_lengths, cat_count, range_predicates, range_count, ids, scores, stats,
  metadata_stats, prefix_pages_or_NULL)` uses the existing statistics layouts.
  It retains vector IO overlap, O_DIRECT and exact slot/scoring order.

`range_api.py` provides typed bounds and a Python `search_where` convenience
wrapper for this adapter. It accepts `lt/lte/gt/gte/eq`, their symbolic aliases,
and inclusive `range: [lower, upper]`. Multiple operators on a field are ANDed;
conflicting intervals are not silently reordered. An empty dictionary matches
any present value. Use an omitted bound, not `None`, for an open interval.

```python
from range_api import search_where

# Handles below are opened from this same static index.
fields = {"published_at": (date_column, "timestamp"),
          "price": (price_column, "float64"),
          "category": (category_column, "category")}
ids, scores, stats, metadata = search_where(lib, index, query, fields, {
    "published_at": {"gte": "2026-01-01T00:00:00Z",
                     "lt": "2027-01-01T00:00:00Z"},
    "price": {"lt": 100},
    "category": {"in": [2, 5]},
}, pages=page_checksums, probes=3072, pool=4000, rerank=400)
```

Timestamp strings/datetimes require an explicit timezone and at most six
fractional digits. Offsets normalize to UTC through integer arithmetic; int64
timestamp inputs already mean microseconds since Unix epoch. Naive timestamps,
booleans, overflow and int→float64 conversions losing integer precision fail.
Dates and integers never pass through a float. Field handle/type mismatches are
rejected. The adapter currently requires the frozen 1024-dimensional corpus;
this wrapper is separate from the production/live collection `where` API.
An index handle still owns shared IO buffers and a ring: it must not execute
concurrent queries. Separate search handles require additional memory. Column
directories also accumulate with the number of open fields; a measured 1 GB
configuration is not a guarantee for arbitrary cell and field counts.

The range builder uses bounded cell buffers. When a two-byte document ordinal
map fits within 256 MiB and the field has at most 65,535 distinct present values,
it first builds a temporary exact dictionary. This avoids gathering eight-byte
values from an input larger than the available file cache. The temporary map is
file-backed and unlinked immediately; the final column still contains the same
exact 64-bit values, byte-identical to a raw import. More distinct values, larger
document counts or unavailable temporary resources use the bounded raw path,
which periodically releases input mappings. `FISSIONDB_RANGE_RAW_BUILD=1`
forces that path. Its random reads can make construction substantially slower.

Query masks/payloads stay batch-bounded. `range_study.py` prepares synthetic
date/price columns, computes independent exhaustive filtered GT, builds and
measures columns, and verifies dense/paged identity. Preparation GT uses a
separate 8 GB budget; build and query checks require 1 GB/no swap.
`measure_ranges.py` selects probes on 16 calibration queries before freezing
64-query dense/paged/paged/dense validation. It reports misses rather than
enforcing a recall threshold by discarding results.

The [113.5M date/range study](../../docs/validation/cascade-ranges-113m-20261122.md)
records measured quality, latency, memory, preparation costs and narrow-range
limitations, plus old-library non-regression controls.

`copy-native` creates and SHA256-verifies a fresh copy of the native residual
payload. Anchors, original cell offsets and the exact base stay shared, so the
original/fresh comparison changes only the residual file's allocation. `build`
rewrites existing 72-byte residual records into the split experimental format;
it is not an ingestion or full index build. The current static adapter retains
the 84-byte experimental record layout, including a redundant explicit base
offset, so reduced query IO does not mean reduced total index storage.

The runnable entry points are:

```sh
python3 experiments/residual_cascade/static_run.py --help
python3 -m pytest -q experiments/residual_cascade/test_static_cascade.py
```

`launch_static113m.sh` creates the 256/512-bit representations and runs a
64-query calibration pilot. After its controls pass, `confirm_static113m.sh`
runs the original native index, its fresh copy and both cascades twice in
opposite order, using 600 historical validation queries. Both scripts use
exclusive start markers, preserve partial results and never overwrite an
existing run. Their paths deliberately name this single research fixture.
`static_summary.py` checks complete panels, source identities, repeatability,
exact native-copy/full512 controls, candidates, recall and measured memory.

Base cache eviction and native context allocation are excluded from search
timing and reported separately. Native exact reranks use the production buffered
reader; the cascade uses aligned O_DIRECT reads. Residual IO is direct in both.
Therefore the cascade/native comparison includes code-path differences as well
as the residual representation; the 256/512 comparison isolates prefix precision
more closely. Concurrent ingestion, filters, deletions and x86 performance remain
outside this immutable experiment.
