# MS MARCO 113M on Scaleway EPYC / AVX2 — 2026-11-29

The complete 252,505,327,245-byte dataset/index/workload transfer finished and
all six source SHA-256 hashes matched on the destination. Two independent
600-query passes then completed on the dedicated AMD EPYC 7232P server.
The median was **95.750 ms**, p95 **108.014 ms**, recall@10 **95.9167%**,
and peak total cgroup memory **757.69 MB**, without swap or OOM events.

This measures local vector search on 113,520,750 vectors of 1,024 dimensions.
It does not include ingestion, filters, BM25, RPC or client/network latency.
The CPU/NVMe qualification is recorded [separately](scaleway-avx2-20261128.md).

## Protocol and provenance

- Source commit `e807a4485a951f96b70bc35feb24b853b11c73de`, GCC 13.3,
  AVX2 enabled, AVX-512 disabled. Native baseline flags:
  `-O3 -march=x86-64 -fPIC -Wall -Wextra -Wno-unused-parameter -std=c11 -fopenmp`.
- Same 200,000-cell index, same 600 historical validation queries (600–1199)
  and execution order, exact GT, 1,536 probes, prefix pool 4,000, 400 reranks,
  top 10, cascade 256/512 bits. The second pass repeats the same queries;
  the pooled set is 1,200 measurements, not 1,200 distinct queries.
- One search CPU, affinity CPU2, OpenMP/BLAS one thread. Each pass has a fresh
  exclusive cgroup with `memory.max=999997440`, `memory.swap.max=0`.
- All three payload descriptors were checked as O_DIRECT/O_RDONLY. The
  harness requests page-cache eviction before opening; no claim is made
  that SSD/controller caches were flushed.
- The destination metadata was rebound only after complete SHA-256 verification.
  Its base-file device/inode binding and checksum changed; cell metadata payload,
  prefix/suffix contents and vectors did not. The source index was not modified.
- The transfer experienced SSH timeouts. Native rsync partial-file reuse and
  automatic retries completed the copy. Benchmarks were launched once after
  the transfer; no interrupted transfer was used for a measurement.

Library SHA-256:
`d979d01769fff365d38f5eb60d9f539357a8e8589425356741f688579306df87`.
Full hardware/build provenance, input hashes and query-order hash are retained
in the [pass reports and raw evidence](scaleway-msmarco113m-20261129/manifest.json).

## Results

MB is decimal. Percentiles in this table use nearest-rank for p95, recomputed
from every raw query row; individual original reports also retain their NumPy
interpolated p95. Opening is excluded from search latency.

| Measurement | Pass A | Pass B | Pooled / maximum |
|---|---:|---:|---:|
| Queries | 600 | 600 | 1,200 |
| Recall@10 | 95.9167% | 95.9167% | 95.9167% |
| Median search | 95.682 ms | 95.765 ms | **95.750 ms** |
| p95 search | 107.863 ms | 108.014 ms | **108.014 ms** |
| Maximum search | 117.123 ms | 117.492 ms | 117.492 ms |
| Opening | 0.625 s | 0.614 s | separate from search |
| Peak process RSS | 521.00 MB | 520.03 MB | **521.00 MB** |
| Peak total cgroup, including charged file cache | 757.69 MB | 735.49 MB | **757.69 MB** |

All memory-event deltas, including `max`, `oom` and `oom_kill`, were zero.
Swap was zero. Native allocation reporting is 233,969,992 shared bytes and
16,777,648 private bytes for one session; this is not a substitute for the
measured process RSS or total cgroup peak.

## Comparison with ARM GB10

The [integrated ARM reference](release-integration-20261126.md) used the same
index, query panel, settings and memory budget. These are separate campaigns
on complete machines, with different processors, storage and builds; they
do not isolate the effect of AVX2 versus ARM instructions.

| Measurement | ARM GB10 | EPYC 7232P / AVX2 |
|---|---:|---:|
| Recall@10 | 95.9167% | 95.9167% |
| Median | 44.245 ms | 95.750 ms |
| p95 | 49.501 ms | 108.014 ms |
| Peak RSS | 515.82 MB | 521.00 MB |
| Peak total cgroup | 731.37 MB | 757.69 MB |

The x86 median is 2.164 times the ARM median. Mean x86 native timings are
15.484 ms routing, 24.089 ms reading, 51.066 ms scoring and 4.950 ms reranking.
ARM mean scoring was 19.900 ms: this stage accounts for approximately 31.17 ms
of the approximately 51.47 ms mean-search difference. This locates a substantial
part of the difference but does not establish its processor/compiler cause.

For every query in both x86 passes, the returned IDs **and ranks**, recall and
all eight candidate/read/byte counters match the historical ARM reference.
Mean work remains 1,845,177.5 first-stage candidates, 4,000 second-stage candidates,
400 reranks and 78.7106 MB read per query. This checks counts, not the identity
of every internal candidate.

Scores are bitwise identical between the two x86 passes. Compared with ARM,
3,692 of 6,000 returned scores differ per pass; the maximum absolute difference
is 2.384185791015625e-7, with no change in ranking or recall. The raw reports
therefore correctly say `complete_with_differences`; they are not rewritten as
bitwise equivalence or an automatic tolerance-based acceptance.

## Timing and measurement limits

Service runtime was 91.362 s for A and 58.615 s for B. Summed search times are
57.427 s and 57.503 s, so the extra approximately 33 s of service A occurred
outside timed searches. Cgroup CPU usage differs mainly in system time
(approximately 50.024 s versus 17.261 s); user time is similar. Preparation
such as the pre-search `posix_fadvise` is a possible cause, not an instrumented
finding. Neither service duration nor whole-service CPU usage is presented as
query latency or pure scoring cost.

The campaign launcher prints a 1.5 MB memory peak for each collected child
unit. Those lines do not represent query peak RAM: the reports read
`memory.peak` inside each live benchmark cgroup and record the much larger
values above. The approximately 1 GB parent-campaign peak includes full-file
verification/cache and is also separate from the search peaks.

The two passes are sequential and establish repeatability, not concurrent QPS,
live-ingestion performance or a sub-100 ms p95. No external workload monitoring
trace was captured during the search, so no stronger isolation claim is made.

The [machine-readable summary](scaleway-msmarco113m-20261129/summary.json), raw
query rows (gzip), full reports, verification records, scripts and logs are
retained with a [SHA-256 manifest](scaleway-msmarco113m-20261129/manifest.json).
