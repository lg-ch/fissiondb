# Atomic live hybrid mutations on the 1M corpus

The full campaign and independent integrity/resource audits passed: 6,000
mutations, 1,534 concurrent searches and 640 final searches. All 320 pairs across
reopening have identical IDs, scores, branch rankings and publication epochs.

`LiveHybridIndex` adds a durable, bounded mutation layer to the immutable 1024d
cascade. Inserts, full replacements and logical deletions become visible in one
SQLite WAL publication together with text, global BM25 statistics and metadata.
The old base version is excluded before candidate admission. Recent vectors are
scored exactly in bounded batches and merged into the dense ranking before RRF.
See [the API and its limits](../live-hybrid.md).

This validates a finite overlay, not unlimited ingestion: the default cap is
100,000 latest delta vectors and 4,194,304 shadowed base assignments. Automatic
compaction into new cascade cells is not implemented. Immutable deleted bytes
are not physically reclaimed. The integration is currently a Python API over
the experimental 1024d cascade adapter.

## Fixed protocol

- Existing aligned 1M MS MARCO passages, 1024d, inherited 200,000 representatives.
  The reference vectors, cells, residuals, metadata columns and original text
  databases were never modified. Each attempt used a private SQLite copy.
- Native O_DIRECT vector retrieval; buffered metadata and SQLite on local NVMe.
  No S3, download, GPU oracle or vector/index rebuild.
- Same prior query budgets: 24,576 probes (49,152 for date0.1% and category+date),
  prefix pool 16,000, rerank 2,000, lexical/dense rank windows 100/100, top10,
  RRF constant 60. These are this sparse inherited hybrid fixture's settings,
  not the default 1,536/400 configuration of the larger vector-only benchmark.
- GB10: search on CPU17, publisher on CPU18, producer on CPU19. One query is
  active at a time; searches overlap mutations. Python monitoring shares CPU19.
- Each measurement process has `MemoryMax=1000000000`, rounded by the kernel to
  999,997,440 bytes, and `MemorySwapMax=0`. RSS includes instrumentation; cgroup
  memory includes charged filesystem cache. File-cache eviction is requested
  before each stage, not before every concurrent query.
- Validation reuses the historical 64-query panel across five filter cases.
  The 16-query panel was used for pilots. This is not a new independent holdout.
- 5,980 operations are scheduled over 300 seconds at 20 operations/s, followed
  by normal publication of the remaining batch and an isolated 20-operation
  tail. Backpressure can extend arrivals; this is a load offered to the API,
  not a maximum-throughput measurement. Full batches publish at 256 operations;
  incomplete batches publish after 60 seconds.
- Workload includes inserts, replacements, deletes, repeated IDs, and category/
  timestamp changes across inclusive/exclusive filter boundaries. Revisions,
  stable IDs, operation-ID replay and crash recovery are also covered by tests.

Acceptance and visibility are distinct. Freshness below is measured from the
durable submit acknowledgement to an observed published watermark. Observations
are timestamped after reading state, at approximately 100 ms intervals; they
give upper bounds, not a latency SLA. In-flight searches retain their old
complete snapshot while the next generation is committed.

## Live measurements

All 6,000 accepted operations were published, leaving no pending journal entries.
The workload issued 1,534 concurrent searches over 435.385 seconds, including
intentional waits for both incomplete batches. The final overlay contains 2,100
vectors and 1,200 base assignment exclusions (9,600 bytes of packed exclusions).

| Measurement | Median | p95 | Maximum |
| --- | ---: | ---: | ---: |
| Durable submit acknowledgement | 1.674 ms | 3.216 ms | 1,266.078 ms |
| Acknowledgement to observed publication | 7.292 s | 13.155 s | 60.328 s |

Opening took 0.381 s; explicit initial assignment-map preparation took 14.399 s.
Both are excluded from search and freshness measurements. The map is built once
on disk; it is reused on reopening. The exhaustive post-mutation oracle took
121.425 s in a separate stage without concurrent load.

The main stream actually acknowledged 5,980 operations over 313.964 seconds,
or 19.04 operations/s. The 370.764-second span between the first and last submit
also includes the intentional pause before the isolated tail; it is not an
active-ingestion throughput interval. The tail's first operation became visible
within 60.188 seconds, confirming the timer without filling a batch. Twelve
observed freshness bounds exceeded 60 seconds slightly; none exceeded 300 seconds.

Search during active arrivals, with a separate final pass after publication:

| Query | Live median / p95 | Final median / p95 |
| --- | ---: | ---: |
| Hybrid, unfiltered | 206.65 / 268.61 ms | 210.82 / 263.68 ms |
| Category approximately 1% | 232.05 / 323.47 ms | 230.83 / 296.67 ms |
| Date approximately 1% | 217.94 / 316.44 ms | 224.08 / 307.52 ms |
| Date approximately 0.1% | 283.91 / 383.17 ms | 280.36 / 365.64 ms |
| Category + date | 361.88 / 454.19 ms | 368.78 / 448.06 ms |

These are not matched, simultaneous A/B latency distributions: the live query
mix repeats while the corpus changes; the final pass runs once per query on the
final corpus. During arrivals the worst category+date query was 984.98 ms and
the worst date1% query 805.25 ms. Median delta processing cost was 2.20–3.76 ms,
including its SQL, scoring and merge/fusion work, not a CPU-only measurement.

The following aggregate additionally includes subsequent drain/tail waits.
Every observation, including cold outliers, is retained. The largest drain-tail
category+date observation was 1,305.82 ms; it is not censored from the evidence.

| Query | Median | p95 |
| --- | ---: | ---: |
| Hybrid, unfiltered | 207.59 ms | 482.13 ms |
| Category approximately 1% | 232.05 ms | 578.54 ms |
| Date approximately 1% | 219.73 ms | 487.82 ms |
| Date approximately 0.1% | 284.84 ms | 415.49 ms |
| Category + date | 364.89 ms | 600.47 ms |

| Stage | Peak observed RSS | Peak cgroup, cache included |
| --- | ---: | ---: |
| Old/new static baselines | 520.79 MB | 742.83 MB |
| Preparation + live workload | 522.22 MB | 999.997 MB |
| Exhaustive oracle | 192.07 MB | 517.84 MB |
| Two final passes / reopen | 596.55 MB | 999.997 MB |

MB denotes decimal bytes. RSS includes the benchmark retaining its raw result
records, especially across the two final passes. The table takes the maximum
of sampled RSS and `ru_maxrss`, not only the value after handles are closed.
The total memory cap was reached, including cache, without OOM or swap. This is
evidence of operation under the cap, not spare memory headroom or a claim that
all of this memory is permanently resident engine state. The detailed audit
reports opening, live, oracle and final-query RSS/cgroup observations separately.
There were 16,813 cgroup `memory.max` limit-hit events during the live stage,
8,135 of them after preparation. No competing Fission benchmark was detected;
desktop/Codex/Firefox activity was present and recorded. This was not a wholly
idle machine. The controller's process-wide concurrent IO cannot be attributed
to an individual search.

## Correctness and the quality reference

The oracle is recalculated on the final published generation. It exhaustively
scans the 1M stored vectors, removes all superseded/deleted base IDs and adds the
latest published vectors. Stored float16 rows and queries are normalized before
the dot product. Metadata eligibility is evaluated independently from raw
columns and mutation replay. Global FTS5 BM25 is filtered before top100; RRF is
recomputed independently.

Published vector hashes, text and metadata are compared with submitted payloads,
not merely read back and trusted as their own ground truth. All concurrent
results are checked against their own publication watermark. They are not
compared with stale pre-mutation ground truth.

The mutations deliberately reuse query embeddings and add unique canary tokens.
Consequently, new/modified vectors can dominate the final exact top10. High
post-mutation recall is a correctness check for this scenario, not proof that
ANN recall improved on the original corpus. The quality audit separately gives
the share of modified IDs and recall on unchanged IDs still in the exact top10.

| Case | Mean RRF top10 agreement | Modified/new share of exact RRF top10 |
| --- | ---: | ---: |
| Unfiltered | 100% | 100% |
| Category1% | 100% | 100% |
| Date1% | 100% | 98.28125% |
| Date0.1% | 99.0625% | 0% |
| Category + date | 100% | 98.28125% |

The date0.1% case finds 634 of 640 unchanged target positions, with a worst
individual RRF agreement of 80%; the mean is not a per-query guarantee. Dense
top10 recall is 100% in this final mutated scenario, but top100 approximation
can still change RRF. Lexical IDs match exhaustive global FTS5, and RRF matches
independent fusion of the returned branches. Across the two final passes,
63,658 common dense scores have maximum native/oracle error 1.43052e-6.

The independent audit also checked 3,000 distinct mutated IDs, 2,100 latest
vector payloads, 1,200 exact base exclusions, 191 canaries, 437,657 metadata
memberships and 2,446 reconstructed RRF results across all validation stages.
It verified 131 frozen source/library hashes and 25 immutable input identities.

The gross empty-overlay guard compares matched query medians with a 3x ceiling
and never changes budgets. Static baselines use CPU17, while this guard's live
calls run on the main thread on CPU19. Its near-1 ratios establish no fine CPU
speedup. Actual concurrent and final searches use CPU17; old/new native static
baselines also use the same CPU17.

## Failures preserved and corrections

1. The first pilot stopped before live writes because its controller compared
   NumPy arrays with scalar inequality. The 32 saved old/new pairs were later
   verified identical, including scores and work counters. The comparison and
   its regression test were corrected; the original failure remains archived.
2. Pilot2 exposed a real implementation regression: the filtered delta query
   joined the full `documents` table. It spent 8–17 seconds in SQL even with an
   empty delta. Its final stage was stopped deliberately. The query now reads
   only `live_vectors`, whose integer primary-key rowid is the stable document
   ID. Four tests check the actual SQL plan and a bounded SQLite VM instruction
   budget on empty deltas. The next pilot's delta cost fell below a millisecond
   at the median. Its 695 mutations remained correct despite the latency failure.
3. The earlier pilot oracle used a normalized-query dot product without
   renormalizing stored half vectors. The engine does renormalize them. This
   oracle was corrected before the final validation; earlier dot-reference
   measurements are retained with their original definition.
4. Pilot3's final score gate stopped at a 1e-6 tolerance. Direct f16 reads and
   independent float64 calculations showed opposite float32 rounding errors in
   the native normalization and oracle dot accumulation. The native helper
   reproduced recorded base scores bit for bit. A documented 5e-6 absolute
   score tolerance was adopted without changing expected IDs, recall, budgets,
   engine or oracle. A separate final supplement changed only output location
   and this tolerance: 160 queries and 80 exact reopen pairs passed, maximum
   common-score error 1.78814e-6. The original failed gate was not overwritten.

The full 6,000-operation validation uses the fixed engine and declared numeric
tolerance from the start. None of these attempts modified the reference corpus.

## Operational limits

- One coordinator owns writes; ordinary `TextIndex` writes are rejected once
  managed, including through previously opened handles. One active query is
  serialized by this adapter; this is not a multi-query throughput benchmark.
- The exact delta scan and shadow preparation cost grow with the overlay.
  This run reaches 2,100 delta vectors, not the 100,000-vector cap. Hitting a
  configured capacity produces explicit backpressure, not silent loss.
- Automatic compaction, bounded long-term operation-ID history, and adaptation
  of this hybrid integration to other dimensions are not established here.
- No assertion about 100M live text, an arbitrary machine, permanent 60-second
  freshness, physical erasure, or maximum ingestion throughput follows from
  this finite single-machine test.

## Evidence

Runtime roots are `/home/chatelet/fission-live-hybrid-1m-20261123-{pilot,pilot2,pilot3,validation}`;
pilot3's numerical supplement is under `pilot3/final-supplement`. Raw failures,
plans, code/library hashes, exact operations, per-query results, resource samples
and independent audits are retained. The adjacent evidence directory contains
[integrity](live-hybrid-1m-20261123/validation-integrity-audit.json),
[metrics](live-hybrid-1m-20261123/validation-metrics-audit.json), reproducible
audit scripts, test logs, and the compressed raw-evidence manifest.

[Raw evidence archive](live-hybrid-1m-20261123/evidence.tar.gz): 16,396,974 bytes,
604 entries, individually hash-verified after decompression. Archive SHA-256:
`452d355ff82caa85e30eec08d00db613e8db2180b7ab2c229d48ae21e3446312`.
The [manifest](live-hybrid-1m-20261123/evidence-manifest.json) records every file.
Databases, vector payloads and raw corpus files are excluded; all failed attempts
and frozen source/library versions remain included. A separate
[activity audit](live-hybrid-1m-20261123/validation-activity-audit.json) records
the sampled process attribution and its limits.

Focused validation covers 99 distinct tests: 21 coordinator tests, 8 real
cascade/BMW integration tests, 54 native exclusion/helper tests and 16 benchmark
protocol tests. The combined run passed 98 and skipped the optional prebuilt
helper check; that exact check then passed with the library explicitly supplied.
The larger native/API regression suite passed 324 tests with one intentional
skip. Text/BMW/metadata regressions passed 152 tests; the one native test blocked
inside the sandbox also passed when run outside it. Crash tests cover durable
acceptance and interruption during publication, without conflating them with
physical power-failure certification.
