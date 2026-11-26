# Preparation for 1B, then 5B vectors

This is a preflight for the integrated engine at `727763f`, not a billion-scale
result or a launched build. No dataset was downloaded, no existing index was
modified and no storage was deleted or rented. The machine snapshot and
arithmetic are saved in [preflight.json](scale-1b-5b-20261126/preflight.json).
All GB/TB below are decimal. These estimates are lower bounds, not measured
peak resource requirements.

## Functional readiness

Mappings, dimensions 1–1024, native-width int8 representatives, dimensional
residual formats, parameterized queries, local index patterns and the console
are implemented. Scalar category, boolean, exact integer/float and timestamp
predicates reach the native engines. Patterns support 1–64 compatible local
indexes; each index has a fixed snapshot during the query. The console exposes
per-index and aggregate storage/native-memory counters, document mutations and
physical deletion with a frozen preview. Total process/cgroup memory remains a
separate measurement. There is no network replication in this scope.

Limits remain explicit: cosine only; AND/comparisons/IN/EXISTS, without OR or
NOT; embeddings supplied by the caller; no automatic schema migration; scalar
Collection metadata; and no universal recall guarantee from dimension defaults.
The retained default probe rule gives 1,152 at 768d and 1,536 at 1024d, capped
by the available cells. More selective filters can need different budgets.

The new targeted checks close a missing combination in the previous coverage:

- [Multi-index tests](../../tests/test_multi_search.py): eight tests passed in
  0.80 s, including hybrid + category + exact timestamp interval, a global
  FTS5/BM25 oracle and independent RRF calculation.
- [Installed HTTP smoke](../../tests/installed_console_smoke.py): two 768d
  collections queried together with vector, BM25, category, timestamp interval
  and int64 predicates. Outside-range, missing-date, wrong-category and adjacent
  int64 values are excluded even when their unfiltered score is better.
- [Logs](scale-1b-5b-20261126/fission-hybrid-four-components-tests.log) and
  [installed HTTP result](scale-1b-5b-20261126/fission-hybrid-four-components-installed-http.log)
  record these correctness checks. They are not latency benchmarks.
- The browser no longer requires a vector for TEXT after changing its input
  source; score labels identify cosine/BM25/RRF. [UI checks](console-query-ui-20261126.md).

## The retained hybrid result around 500 ms

The [date-index campaign](hybrid-date-range-index-1m-20261122.md) measured the
complete semantic + BM25 + category + date-range query, on **1M** MS MARCO
passages, not 113M or 1B:

| Cache regime | Median | p95 | RRF agreement@10 |
|---|---:|---:|---:|
| SQLite evicted before each query | 519.42 ms | 599.52 ms | 99.8438% |
| Bounded SQLite cache reused | 372.85 ms | 465.39 ms | 99.8438% |

The category/date intersection selected about 0.5% of documents. The measured
peak cgroup memory of the indexed candidate was 798.83 MB. The exact reference
was the RRF of the two exact top-100 lists, not human relevance judgments.

The retained path is present in the product: `Collection.create()` explicitly
builds the ordered-value covering index; `LiveHybridIndex` sends the same
predicates to native BM25, the cascade and the live delta; the cascade filters
before candidate admission; and multi-index search supplies common BM25 corpus
statistics before one global RRF. Old standalone text databases still require
an explicit `build_ordered_index()` if that index is absent.

The historical settings were 49,152 probes, a 16,000-candidate prefix pool and
2,000 exact reranks for this case, on 200,000 cells inherited from the 113M
index. They are not the product defaults of 1,536 / 4,000 / 400 at 1024d.
Neither those timings nor that quality transfer automatically to default
settings or new corpora. The recent 44 ms result is vector-only. Repeat this
combined workload with the installed engine before extrapolating it.

## Storage admission

Measured available capacity was about 329.2 GB on the local NVMe and 4.046 TB
on the USB SSD. The USB device is a separate storage tier; any query reading
original vectors from it must be reported as NVMe+USB, not all-NVMe.

For a 256/512-bit cascade and an explicit hypothesis of two assignments per
document, each assignment occupies 36 prefix bytes plus 48 suffix bytes.
Thus the record payload is 168 bytes/document, not just a 64-byte residual.

| Target | float16 originals | Cascade records | Minimum combined payload |
|---|---:|---:|---:|
| 1B × 768d | 1.536 TB | 0.168 TB | 1.704 TB |
| 1B × 1024d | 2.048 TB | 0.168 TB | 2.216 TB |
| 5 × 1B × 768d | 7.680 TB | 0.840 TB | 8.520 TB |
| 5 × 1B × 1024d | 10.240 TB | 0.840 TB | 11.080 TB |

These exclude cell alignment, routing/checksum metadata, scalar columns, text,
BM25 postings, live assignment mappings, WAL, construction temporaries and
independent snapshots. Two aligned streams add less than 8,190 bytes per cell.
Actual assignments and populated cells must be measured on the pilot.

The present NVMe cannot admit even the 1B original-vector file. One shard's
base+codes can fit on the USB disk before exclusions, but that does not prove
that the complete build fits. Five billion do not fit in the currently free
space, even before text and temporary files. No cleanup is implied by this plan.

## Construction and memory gates

1. **Initial bulk construction is missing from the mapped API.** New mapped
   collections use a live delta capped at 100,000 vectors. Repeatedly importing
   one delta and fully compacting the collection would repeatedly rebuild the
   old corpus. Prepare a resumable streaming initial-build path instead.
2. **The current compaction builder scans all representatives.** Its frozen
   `abuild` invocation does not select the accelerated coarse/graph route.
   The graph builder remains experimental; the existing `--coarse` option
   requires an already-built index over the same rows, so enabling that option
   alone does not solve a new 1B ingestion.
   Qualify that acceleration against exact assignment/recall before the 1B
   build; do not silently accept its routing error. Conversion, metadata and
   lexical construction must all remain streaming and resumable.
3. **Opening duplicates the routing metadata.** `sc_open()` reads all of
   `meta.bin`, then allocates and copies its component arrays. With the current
   compaction default `K=ceil(N/(2*d))`, 1B implies about 651,042 cells at 768d
   or 488,282 at 1024d. Estimated steady native allocations before padding,
   query scratch and scalar fields are about 728/722 MB. The existing temporary
   duplicate raises the estimated opening footprint to 1.44/1.43 GB, already
   above 1 GB before Python, SQLite or cache. Remove that duplicate before
   claiming the 1 GB target at this scale; then measure the complete cgroup.
4. **Build RAM is a separate budget.** Float32 and int8 representative matrices
   alone require about 3.33 GB for 768d (builder transform 1024) or 2.50 GB for
   1024d at those cell counts. This is not an observed peak and excludes
   workspace, including a temporary sampling bitmap of about 1 GB at 1B.
   The current offline compaction capacity guard estimates at least
   3.672/4.696 TB of additional destination space, plus per-field and SQLite
   allowance, while retaining the source. It is not the future streaming
   builder's footprint.
5. **Five billion require multiple indexes.** Native uint32 document IDs have
   a reserved sentinel. Use namespaced `(index,id)` results from five distinct
   1B shards; do not concatenate into one overflowing ID space. The existing
   coordinator keeps its indexes resident. Five loaded shards do not magically
   share one shard's RAM; measure aggregate memory and cold-open cost separately.
   Its searches are currently sequential. Five 768d shards imply about 3.64 GB
   of native steady allocations before Python, lexical indexes, filters or
   per-query workspace; they are not a distributed 1 GB process.

These are concrete pre-launch blockers, not measured failures of billion-scale
recall. Small fixture success and analytical estimates do not establish memory,
build speed, latency or quality at 1B.

## Corpus, truth and sequence

The corpus is not selected yet. One candidate already investigated in the
project is [FineWeb2-embedded](https://huggingface.co/datasets/epfml/FineWeb2-embedded):
its card lists approximately 3.98B documents, text/dates/language metadata, and
768d XLM-RoBERTa mean-pooled embeddings per 512-token chunk. Document count and
passage-vector count differ. This is not a retrieval-trained embedding model.
Before choosing it, pin its revision and verify chunk/text alignment and the
query embedding recipe. Do not average chunks implicitly or assume five
billion distinct documents. Natural categories such as language/domain are
different from editorial topic labels and should be named accurately.

Freeze real, disjoint query and calibration panels, with source/model manifests
and sampling spread across partitions. Duplicating MS MARCO to reach 1B may be
a storage stress test, but cannot be called an independent 1B recall benchmark.
Retain duplicate/tie statistics and delta-cosine alongside strict recall.

The cosine reference must normalize the served float16 vectors exactly as the
current scorer does. `fissiondb.ground_truth.exact_top_k` streams this reference;
old lexical-cascade truth scripts that omit post-float16 normalization must not
be reused unchanged. Filter predicates must be applied during the exhaustive
scan. At scale, stream eligible IDs or evaluate predicates by block instead of
materializing billion-element allowed-ID arrays in Python. Use exact filtered
BM25 and a specified top-window RRF reference, including common corpus
statistics across shards.

Run in this order:

1. Recheck the retained combined hybrid workload with the installed engine.
2. Fix bulk construction/opening admission and validate them on small fixtures.
3. Build a fresh 1M complete-schema pilot, then 10M and 100M prefixes. Measure
   physical storage, text/posting expansion, build RAM/rate and query quality.
4. Admit and build 1B only after the measured footprint fits with workspace.
5. Extend to five independently identified 1B shards and query the pattern.

For each size, distinguish vector-only, BM25, hybrid, category, date ranges and
their intersections at several actual selectivities. Freeze budgets before the
held-out panel. Record recall@10/@100, RRF agreement, delta-cosine, p50/p95/p99,
phase timings, bytes/IO, RSS and total cgroup peak, opening and preparation time,
OOM/swap, and concurrency. Measure acknowledged ingestion and publication delay
separately, then query during ingestion. CPU cores and build/search memory
budgets must be explicit. No 500 ms or 1 GB extrapolation is a pass criterion
until it has been measured on the corresponding workload.
