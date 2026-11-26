# First public release

Agreed scope: Linux x86-64 and ARM64 with ARMv8.2-A dot-product/FP16 support,
local SSD, vector/text/hybrid retrieval,
typed metadata, bounded live mutations, shared query sessions, and local console.
Multiple local indexes do not require network replication. This document tracks
implementation separately from installed-artifact and large-corpus qualification.
It is not a release announcement.

## Implemented in the development checkout

- [x] Promote the retained cascade to `src/cascade` and packaged Python adapters.
  Package build definitions include the anchor engine, cascade variants, native
  BM25 scorer and console assets; queries do not compile code or import experiments.
- [x] Support 1–1024-dimensional cascade input with native-width representatives
  and TQ4/TQ2/TQ1 residual precision. Small fixtures cover dimensions and live
  vector width. Large-corpus recall qualification is a separate gate below.
- [x] Persist versioned mappings and validate documents, typed predicates,
  embedding contracts and cross-index mapping compatibility.
- [x] Compile a small parameterized query language and JSON queries to the same
  representation, rejecting unsupported operators and unbounded input.
- [x] Expose `Collection` creation, durable upsert/delete, explicit/scheduled
  publication, vector/text/hybrid retrieval, inspection and shared sessions.
  Native lifecycle tests cover restart, idempotence and admission limits.
- [x] Provide offline complete snapshots and verified restoration at a new
  location, including pending mutations, column bindings and immutable codes.
  Tests include a nonempty frozen base with replacements/deletions and exact
  int64, float64, timestamp and boolean metadata.
- [x] Provide CLI mapped creation, JSONL import, preparation recovery, manual
  consolidation, snapshot and restore commands, with guides distinguishing
  the mapped and legacy APIs.
- [x] Integrate the local console: typed creation/mutations, index-name patterns,
  vector score merging, bounded admission, fixed-list physical deletion previews
  and separate native/RSS/disk accounting. Native HTTP tests and browser QA cover
  small mapped collections, hybrid search and exact int64 editors.
- [x] Consolidate a closed, fully published collection into new immutable cells,
  preserving stable document IDs, exact stored vectors, metadata, revisions,
  deletion semantics and operation receipts. Pending operations must first be
  published; the source is retained. The collection/backup/consolidation suite
  passed 46 tests after the restoration guard correction. Rebuilt ANN
  partitions still require recall validation.
- [x] Execute local multi-index text/hybrid queries using common BM25 corpus
  statistics before candidate pruning and one RRF over the combined branch
  windows. Seven coordinator tests and 89 native/global lexical tests passed.
  Snapshot stability is per index, without a distributed atomic publication.

A newly created mapped collection still begins with a bounded exact-scored live
delta; it must not be advertised as unlimited adaptive cascade ingestion. The
console's source-checkout tests do not replace installed-artifact qualification.

## Remaining delivery gates

- [x] Build the source archive and an ARM wheel from it, then qualify the
  installed package outside the checkout: all eight native cascade variants,
  CRUD, consolidation, restart, backup/restore and real console HTTP routes.
  The packaged 768d hybrid pattern smoke preserves exact int64 metadata.
  Repeated for the final console-asset rebuild: wheel `d4e61f9b…`, with
  72 runtime source files matching the source archive and checkout and 33
  packaged Python/asset files matching the wheel.
- [x] Qualify the ARM container's native libraries and API/HTTP smoke under a
  1,000,000,000-byte memory cap without swap or external networking, using the
  explicit profile allowing io_uring. No buffered-IO fallback was introduced.
  This is small-fixture runtime qualification, not a large-index memory result.
  Latest tested image: `75a46945…`; full source suite: 744 passed, 10 skipped
  (seven x86 checks and three CPU microchecks that passed separately). The
  hardened comparison checker also passed its separate 40-test suite.
- [ ] Repeat installed-artifact and container qualification on x86. ARM success
  does not validate x86 dispatch or establish cross-platform latency.
- [x] Re-measure the retained 1024d reference: same IDs, scores, eight work
  counters, contiguous IO, O_DIRECT, recall, latency and total cgroup memory.
  The installed `abba-cflags` A/B/B/A passed: 95.9167% recall@10, 44.245 ms
  median, 49.501 ms p95 and 731.37 MB peak total cgroup memory. Three earlier
  failed comparisons are preserved. The final browser-asset rebuild has
  identical loaded native code/data except build-ID notes and identical Python
  runtime files; its installed API/HTTP checks passed again. This qualifies
  the retained workload, not every corpus, concurrent workload or machine.
- [ ] Measure the integrated cascade on dedicated x86 CPU/local NVMe hardware;
  profile existing AVX2/AVX-512/F16C kernels before adding missing optimizations.
  No dedicated x86 measurement of this integrated build is available yet.
- [ ] Validate useful recall defaults on representative lower-dimensional
  corpora. Dimension-based cell/probe defaults are not a universal recall SLA.
- [ ] Publish a versioned artifact, quickstart and explicit operational limits
  after these gates pass. No stable release is declared by this checklist.

The [2026-11-26 integration record](validation/release-integration-20261126.md)
pins the tested wheel/image, test results and corrected Docker failures. The
artifacts are local development outputs; no package or image was published.

## Subsequent scale qualification

The [1B–5B preflight](validation/scale-1b-5b-preflight-20261126.md) records
current storage capacity, mapped bulk-build and opening-memory blockers, the
retained combined hybrid baseline and the new installed HTTP checks. The
billion-scale campaign is prepared, not launched or qualified.

Measure 1B in one index, then multiple indexes totalling up to 5B. Current native
document IDs are uint32 with one reserved sentinel: a single 5B index needs a
format/identity change. At 1024d float16, vectors alone require 2.048 TB per
billion, excluding codes, text, metadata and build/backup space. Check actual
capacity before downloading datasets or reserving resources.

Network replication/failover, global distributed BM25, automatic consolidation,
native Windows/macOS and built-in embedding generation are outside the first
release. Existing x86 SIMD kernels are retained; dedicated measurements must
identify remaining bottlenecks in the integrated path.
