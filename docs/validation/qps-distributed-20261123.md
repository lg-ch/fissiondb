# Shared query sessions and resource-bounded QPS — GB10, 2026-11-23

The static cascade now supports concurrent query sessions sharing immutable
anchors, cell directories, checksums and metadata directories. Each session
owns its IO ring, file descriptors, two 8 MiB IO buffers and query scratch.
The live hybrid coordinator uses a FIFO pool, one SQLite snapshot per request,
and its existing single publisher. Publication does not wait for a query slot.

This validates **local concurrent retrieval**, not a distributed service.
The new `fissiondb.federation` reducer merges comparable shard scores and applies
RRF only after global branch reduction. Its correctness is unit-tested.
Network fan-out, replication, failover and global cross-shard BM25 statistics
are still design work described in [the architecture note](../distributed-retrieval.md).

## Method

- Real DGX GB10, ARM dot-product/FP16 build, local NVMe, CPUs 17/18/16/19 of the
  same performance-core type. NVMe model ESL04TBTLCZ-27J4-TYN, nominal 4 TB.
  Native OpenMP and BLAS threads fixed to one.
- Every worker service limited to **1,000,000,000 bytes** (kernel-aligned
  999,997,440), no swap. Native payload descriptors checked for read-only
  `O_DIRECT`. Source vectors/indexes unchanged; no indexing during measurement.
- Bounded closed-loop clients, normally one per session. One request executes
  per worker. Client/controller/resource logging share the allocated CPUs;
  there is no extra load-generation core hidden outside the budget.
- Sixteen warmup requests, then 30-second measurement windows. QPS counts
  completions received within the window. Issued requests completing afterward
  remain in latency distributions. Dispatch wait, execution and return wait
  are recorded separately. This is local saturation at the tested concurrency,
  **not an open-loop latency SLA or proof of an absolute global maximum**.
- Opening, initial eviction and warmup are excluded from QPS/latency. RSS/PSS,
  total cgroup/cache memory, CPU, physical IO and pressure are retained.
  Whole-process/cgroup peaks include opening; query-only peaks are sampled.
- One native handle is forked for shared sessions. Independent-handle controls
  open the same files twice on the same SSD, duplicating native user-space
  index state. They are **not two network replicas or two independent disks**.
- Source trees, libraries, plans and input identities/hashes are frozen per
  campaign. A benchmark failure keeps its evidence and uses a new directory
  for a corrected attempt.

## Vector retrieval: 113,520,750 MS MARCO vectors, 1024 dimensions

Same cascade256, 200,000 cells, 1,536 probes, prefix pool 4,000 and 400 exact
reranks as the existing [113M validation](cascade113m-20261117.md). The reused
600-query query-to-document validation panel has exhaustive top-10 ground truth.
Each response is checked against the historical serial IDs, exact scores and
eight native candidate/IO counters. Every configuration covers all 600 queries;
recall@10 is **95.9167%**, unchanged. No retrieval parameter is retuned.
Coverage is aggregated across repeats: the slower second one-session pass
completes only 424 distinct queries in its fixed window; the other main passes
cover all 600. The audit compares common query IDs when investigating timing
differences rather than treating those request mixes as identical.

| Allocated cores | Active sessions | Ownership | Observed QPS | End-to-end p50 / p95, ms | Query RSS peak, MB |
|---:|---:|---|---:|---:|---:|
| 1 | 1 | shared | 17.18 | 48.34 / 84.64 | 307.14 |
| 2 | 2 | shared | 29.70 | 65.96 / 84.83 | 322.63 |
| 4 | 4 | shared | 37.18 | 96.78 / 159.36 | 348.04 |
| 2 | 4 | shared | **40.25** | **98.42 / 116.71** | **347.82** |
| 1 | 4 | shared, single diagnostic | 29.20 | 136.63 / 154.45 | 346.24 |
| 2 | 2 | independent, single diagnostic | 35.67 | 55.78 / 62.82 | 554.88 |

The first three rows pool two passes in order 1/2/4/4/2/1. The two-core,
four-session supplemental passes measured 40.5 and 40.0 QPS. The last two rows
are single diagnostics. **Do not interpret the independent-handle QPS as a
proven speed advantage**: it was measured later, without a paired ABBA control.
The useful conclusion there is the extra allocation/RAM, not speed attribution.

For four sessions on two cores:

- 2,415 completions inside two 30-second windows; 2,423 including drain.
- p99 124.60 ms; maximum 135.20 ms; no query/result errors.
- Mean process CPU 1.37 cores, 33.96 CPU-ms/query; physical reads 78.72 MB/query
  and 3.17 GB/s. These include the local harness overhead.
- Shared native allocation 233.97 MB, private native buffers/headers 67.11 MB
  across four sessions. Additional query scratch is measured, not included in
  these allocation counts.
- Query RSS/PSS peaks 347.82/332.02 MB; process peak including opening 525.10 MB.
- Total cgroup peak **741.29 MB**; sampled query-period total/cache peak
  564.88 MB. Zero memory-limit hits, OOM or swap in these two passes.
- Opening 0.354 and 0.337 seconds, outside query timings.

There is real IO variability. The one-session passes measured 20.27 and
14.10 QPS; their CPU work/query and score time stayed close while read/rerank
time increased. The earlier short pilot measured 22.8/45.2 QPS on one/four
cores. All these observations are retained, rather than selecting the fastest
run. The supplemental two-core result is a useful demonstrated operating point,
not proof that two cores are intrinsically faster than four.
The [independent activity audit](qps-distributed-20261123/vector-activity-audit.json)
compares common query IDs: score time and CPU/query remain stable, while IO
wait rises. No competing large disk reader was sampled. SSD temperature rose,
but the evidence does not establish thermal throttling. Desktop activity was
present; this was not an isolated bare OS benchmark.

### Checking saturation beyond four sessions

A supplementary fixed 4/8/16/16/8/4 schedule on two cores, followed by two
16-session passes on four cores, tests whether more in-flight queries increase
throughput. Search budgets, corpus, memory limit and historical checks remain
unchanged.

| Cores | Sessions | Clean observed QPS | p50 / p95, ms | Query RSS peak, MB |
|---:|---:|---:|---:|---:|
| 2 | 4, later control | 40.03 | 99.12 / 115.51 | 347.67 |
| 2 | 8 | 40.42 | 192.51 / 224.74 | 399.90 |
| 2 | 16 | 40.47 | 375.79 / 462.00 | 502.03 |
| 4 | 16 | 38.12 | 389.91 / 584.59 | 501.27 |

Eight and sixteen sessions produce effectively the same throughput as four on
two cores, with much longer response times. The 16-session p99s reach about
one second. These are saturation observations for this hardware/workload;
more active requests are not useful here. Four sessions on two cores are the
recommended starting point for **this vector-only workload**, not a universal
CPU/SSD configuration. All clean groups cover all 600 queries with unchanged
95.9167% recall, and remain below 1 GB without memory-limit hits/OOM/swap.

The first four-session control overlapped the quality audit's file rehash for
approximately 7.23 seconds. Its verified 40.4 QPS result is retained in the raw
campaign but explicitly excluded from clean performance comparisons. The
exclusion is based on external concurrent work, not on its measured latency.
The later control is clean, as are the eight- and sixteen-session passes.
[Exclusion record](qps-distributed-20261123/vector-saturation-exclusions.json).
The activity trace corroborates concurrent audit CPU work but records no
additional physical read bytes for it; this is not proof of competing NVMe
reads. The [saturation audit](qps-distributed-20261123/vector-saturation-activity-audit.json)
also preserves the last 16-session/four-core pass at 33.33 QPS, p95 848.06 ms
and maximum 1,330.32 ms. Its slower portion remains in the table above.

## Hybrid retrieval

The complete hybrid campaign uses the already published 6,000-operation live
snapshot over the aligned 1M corpus, including 2,100 delta vectors and 1,200
base shadows. Each campaign uses a coherent SQLite backup including its source
WAL; the source is not checkpointed or mutated. Search-only measurements do not
include concurrent ingestion. The final IDs, scores, both branch rankings,
published epoch and candidate/IO counters must match the frozen serial result.

This 1M subset retains 200,000 inherited cells from the large index and uses
24,576 probes (unfiltered/date) or 49,152 (category+date), pool 16,000, 2,000
reranks and global branch windows of 100. It is a deliberately strict sparse
fixture, **not a freshly optimized 1M index**, and cannot be compared directly
to the 1,536-probe vector-only MS MARCO latencies above.

Eighteen verified passes, 540 seconds of measurement and 4,257 completed
requests including drain. Each row pools two 30-second passes and covers all
64 validation queries for its predicate. Allocated cores equal active sessions
in this table; no four-session/two-core hybrid measurement is claimed.

| Predicate | Cores / sessions | QPS | End-to-end p50 / p95, ms | Query RSS peak, MB | Total cgroup peak, MB |
|---|---:|---:|---:|---:|---:|
| Unfiltered | 1 / 1 | 4.75 | 208.25 / 250.22 | 354.62 | 703.97 |
| Unfiltered | 2 / 2 | 7.40 | 266.69 / 358.18 | 390.82 | 740.85 |
| Unfiltered | 4 / 4 | 12.80 | 279.52 / 459.95 | 447.37 | 800.01 |
| Date ≈1% | 1 / 1 | 4.42 | 218.30 / 294.29 | 378.38 | 786.69 |
| Date ≈1% | 2 / 2 | 8.32 | 228.89 / 322.98 | 407.46 | 816.93 |
| Date ≈1% | 4 / 4 | 14.22 | 274.10 / 375.08 | 425.11 | 836.31 |
| Category + date | 1 / 1 | 2.48 | 367.87 / 739.78 | 398.54 | 838.59 |
| Category + date | 2 / 2 | 5.43 | 364.25 / 433.81 | 461.03 | 902.27 |
| Category + date | 4 / 4 | 10.43 | 381.04 / 443.16 | 492.37 | 935.80 |

All comparisons preserve IDs, exact scores, both branch lists, native work and
published epoch 6,000/generation 3,937. Agreement@10 with the exact hybrid
reference is 100% on these three published-snapshot cases. As documented in
the [live study](live-hybrid-1m-20261123.md), added query-vector canaries dominate
these final top tens; this is **not evidence of 100% general ANN recall or RAG
relevance**. The useful result here is unchanged ranking under concurrency.

No memory-limit hits, OOM or swap occurred in any confirmed hybrid pass. All
SQLite clones remain byte-identical after the runs. Four category+date sessions
use 3.43 CPU cores on average, versus 2.13 for unfiltered queries. Thread/CPU
allocation therefore depends on the workload; the vector-only two-core result
does not determine the hybrid configuration automatically.

The category+date one-session p95 includes the slow second pass; it is not
discarded as an outlier. The two four-session unfiltered passes also vary
(10.1 and 15.5 QPS). These measurements support resource sizing and expose IO
variability, not a claim that increasing concurrency necessarily improves tail
latency. A production admission-rate/SLO test remains separate work.
The [independent resource audit](qps-distributed-20261123/hybrid-resource-activity-audit.json)
recomputes all 18 passes and preserves the second AND/one-session pass's
1,021 ms p95 and 1,204 ms maximum. Its excess time is predominantly native
read waiting, not session admission; the underlying hardware cause is unknown.

## Correctness, failure history and remaining scope

Native regression: 336 passed, one intentional skip, followed by 16 final
session tests (overlapping the regression). These cover concurrent searches,
256/512-bit formats, category/range/shadow masks, parent-first and reverse
closure, fork/close races, descriptor release and isolated late checksum errors.
Live coordinator: 28 unit tests and 10 native integrations pass, including
publication while every reader is occupied. Federation: 18 tests pass. QPS
harness: 13 tests pass, including bounded scheduling, deadlines/error handling,
WAL backup and permitted temporary tokenization writes.

The first hybrid pilot completed its queries with matching results, then
failed a harness assertion that required `total_changes` to remain unchanged on
readers. The tokenizer legitimately writes private TEMP tables. The persistent
database hash and logical state remained identical. The corrected guard checks
writer changes, records reader TEMP changes, and still verifies the complete
database hash, logical snapshot and results. The failed pilot is preserved;
its timings are excluded from confirmed hybrid results. No engine change or
retrieval retuning was needed for this correction.

Active query sessions are bounded, but application threads waiting in the API
are not; a server needs its own bounded admission queue/deadlines. The benchmark
provides such a queue. The live overlay still has its previously documented
capacity limits and no automatic compaction. These changes do not claim
network replication, automatic leader election or cross-shard transactions.

## Evidence and reproduction

- [Vector resource matrix](qps-distributed-20261123/vector-validation-metrics.json),
  [four sessions/two cores](qps-distributed-20261123/vector-cpu-budget-metrics.json),
  [saturation matrix with explicit exclusion](qps-distributed-20261123/vector-saturation-metrics.json).
- [Hybrid resource matrix](qps-distributed-20261123/hybrid-validation-metrics.json)
  and [independent quality audit](qps-distributed-20261123/quality-audit.json).
- [Hardware/OS inventory](qps-distributed-20261123/environment.json),
  [compiler and native dependency hashes](qps-distributed-20261123/compile.json),
  [test commands and provenance](qps-distributed-20261123/tests.json).
- [Raw evidence archive](qps-distributed-20261123/evidence.tar.gz): 22,524,662
  bytes, 630 entries, including frozen sources/libraries, all query traces,
  plans, references, failed pilot and audit revisions. SHA256
  `778860969abaedabad18f83ea5e46063c383e7f6776ae6eed4093d7edbd6b37a`.
  [Per-file manifest and verified archive roundtrip](qps-distributed-20261123/evidence-manifest.json).

The archive excludes multi-GB SQLite/vector/index payloads. Existing fixture
identities and source paths are recorded in plans. Runners are
`experiments/lexical_cascade/bench_qps.py` (`prepare`, `run`, `worker`) and
`experiments/residual_cascade/bench_shared_qps.py` (including `cpu-budget` and
`saturation` schedules). `summarize_qps.py` recomputes metrics; its optional
`--exclusions` argument requires explicit named passes and reasons. Do not
rerun into an existing output directory or overwrite the reference indexes.

The independent audit initially selected the wrong historical pool because
the reference file contains both 4k and 8k ablations; its corrected result
filters 1,536/4,000/400 explicitly. Earlier audit revisions are retained as
audit history, not as engine failures. The final quality audit is PASS.
