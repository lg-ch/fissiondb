# Scaleway EPYC 7232P: AVX2 and local NVMe qualification

Measured on 28 November 2026, source commit `e807a44`, on an EM-B220E-NVMe
dedicated server in AMS2. This qualifies CPU kernels and filesystem IO, not
end-to-end corpus retrieval latency, corpus recall, or the 1 GB search budget.
Raw logs, fio JSON, commands and hashes are in
[the evidence directory](scaleway-avx2-20261128/manifest.json).

## Hardware and preparation

- AMD EPYC 7232P, 8 physical cores / 16 threads, 64 GB RAM.
- Two Samsung `MZVLB1T0HALR-00000` NVMe drives, 1,024,209,543,168 bytes each.
  Both negotiated PCIe 8.0 GT/s x4 (Gen3).
- Ubuntu 24.04.5 LTS, GCC 13.3. Baseline `-O3 -march=x86-64`, without global
  fast-math or FMA flags; per-function AVX2/FMA dispatch enabled, AVX-512 disabled.
- Default installation uses RAID1 for the root filesystem. Initial RAID
  synchronization was allowed to finish before measurements. Its temporary
  speed limit was raised from the system 200,000 kB/s to 2,000,000 kB/s, then
  restored to `system` before the tests. The fio mdstat snapshot has no resync.
- The initial setup stopped on cloud-init exit 2. Inspection showed `done`,
  no fatal errors, and recoverable network/DNS warnings during boot. Setup was
  resumed only after checking those conditions; no measurement came from that
  failed setup attempt.

## AVX2 correctness and microbenchmarks

Search CPU microbenchmarks ran on CPU0 with one thread. All stage exit codes
were zero. The native integer checker passed 147,456 exact comparisons and
guard-page tests. Floating kernels passed dimensions 1 through 1024 and guard
pages (`mode=1`, `wide=0`). The Python correctness pass had 27 passed and four
expected skips: one unavailable AVX-512 comparison and three opt-in benchmarks.
The second pass enabled those benchmarks: 24 passed, no skips.

| Hot-buffer work | Historical implementation on same EPYC | Current implementation | Current / historical |
|---|---:|---:|---:|
| 1,048,576 prefix scores, 256 bits | 10.088 ms | 10.420 ms | 1.033 |
| 1,048,576 candidates plus top-4,000 heap | 18.527 ms | 18.707 ms | 1.010 |
| Weights for 1,536 anchors x 1,024 dimensions | 8.142 ms | 7.838 ms | 0.963 |

These are medians over the alternating comparisons in the existing harness.
Reference/current checksums match for every case. This is a passed regression
gate, not an overall speedup or a full-vector-query timing. The build succeeded
with 730 `-Wmisleading-indentation` warnings; its complete compressed log is
retained. No claim of a warning-free build is made.

## Filesystem reads

fio uses an initialized 8 GiB disposable file on the RAID1 filesystem,
`direct=1`, `libaio`, one job, a 3-second ramp and a 20-second measurement per
case. No source dataset or raw device was written. Every fio job returned zero.
The reported queue depths were reached. CPU placement was not pinned for fio.
GB/s is decimal; block sizes are binary. These are filesystem-level aggregate
rates, not measurements of one individual SSD.

| Read pattern | Outstanding IOs | GB/s | IOPS |
|---|---:|---:|---:|
| Sequential, 1 MiB | 1 | 2.052 | 1,957 |
| Sequential, 1 MiB | 32 | 4.511 | 4,300 |
| Random, 64 KiB | 1 | 0.313 | 4,777 |
| Random, 64 KiB | 8 | 1.663 | 25,369 |
| Random, 64 KiB | 32 | 3.140 | 47,909 |
| Random, 4 KiB | 32 | 0.405 | 98,844 |

At 3.140 GB/s, 100 decimal MB corresponds arithmetically to 31.8 ms of transfer.
That is not a measured FissionDB latency: actual queries mix block sizes, IO
dependencies, scoring and reranking. O_DIRECT bypasses the filesystem page
cache; it does not flush device/controller caches. These are short individual
fio runs, not a sustained multi-hour or concurrent-ingestion qualification.

The overall preparation/qualification service had a 4 GiB cgroup ceiling and
zero swap. Its reported approximately 1 GiB peak includes dependency setup,
compilation, fio and charged cache; it must not be presented as query RAM.
Actual MS MARCO retrieval, recall, p50/p95 and a fresh 1 GB query cgroup were
subsequently measured on the unchanged transferred index; see the
[29 November retrieval report](scaleway-msmarco113m-20261129.md).
