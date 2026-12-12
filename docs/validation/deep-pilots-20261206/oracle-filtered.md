# Filtered exact oracle preparation

`oracle_filtered.py` is a private optional oracle preparer. It does not modify `evaluate.py`, existing truth, ANN parameters, or measurements. The original 1M truth remains SHA256 `7608fc44bb06213cde7ea0ce6ad0eefd56affb8bb02e3b10b21ac063ec620c24`.

## Interface

```sh
OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 python3 work/production-scale-20261206/billion/oracle_filtered.py \
  --base /absolute/private/base.f16bin \
  --vectors /absolute/private/query-vectors.npy \
  --cases /absolute/private/cases.json \
  --output /absolute/private/new-filtered-oracle
```

The output must be a new directory. `--resume` explicitly resumes an owned checkpoint or validates and reuses a completed artifact. An existing unowned directory is refused. Defaults are 32,768 rows/chunk, a durable checkpoint every 32 chunks, and top10. Source identity, query bytes, predicate panel, source-code SHA, NumPy version, and chunk/checkpoint settings form the immutable contract.

Python interface:

```python
oracle(base, vectors, cases, proof, *, chunk_rows=32768,
       checkpoint_chunks=32, top_k=10, resume=False,
       stop_after_chunks=None)
```

`base` and `proof` accept paths; `vectors` is the 2-D query array and `cases` is the existing list with integer `category`, `lower` and `upper` (and matching `where`, when present). `proof` is a dedicated new oracle directory, **not** an already populated `evaluate.setup` proof directory. `stop_after_chunks` is only for the explicit resume test. A complete call returns the oracle report and writes `truth.npz` with the compatible `ids`, `scores`, `eligible` arrays, `oracle.json`, `oracle-contract.json`, and durable `oracle-progress.json`. Future integration must deliberately adopt or reference these completed files and their SHA; this code does not do that automatically.

## Exactness and bounded work

FP16 source rows and queries use the same float64 L2 normalization and einsum norm as the current oracle. Metadata uses the identical uint64 category/date generator and presence rule, without converting dates to floating point. Disjoint category/date intervals select eligible documents and queries before the matrix products. Every eligible document/query pair is scored exactly once.

Candidates near the local top10 boundary are retained with a conservative `(4*d + 32) × eps64` rounding guard. They receive the same canonical FP64 einsum dot reduction before merging, ordered by score descending then document ID ascending. The final top10 is re-read from immutable FP16 source and rescored; equality is required before publication. This avoids assigning different ordering to duplicate vectors just because BLAS kernel shape changes. Scores can differ from the original full-GEMM oracle by a few FP64 ULPs; the observed differences are quantified below.

Memory scales with chunk rows, dimensions, queries and their interval groups, not corpus length. The fixed DEEP80-query/96d default uses only small chunks and top10 state. Preparation should still run in a separate cgroup with an explicit total RAM cap and no swap. File eviction is targeted to consumed source ranges; no global cache drop is used.

Checkpoints contain coverage, eligibility counters and retained top10 IDs/scores. They are atomically fsynced. Resume checks the immutable contract and begins after the last durable chunk. Source identity is checked before checkpoints, after the scan and after final rescoring. Failures are retained as timestamped evidence. No whole-source SHA is invented; source identity is bound to the previously verified preparation.

## Measured validation

The test used the real served 1,000,000-row DEEP96d FP16 corpus and all 80 frozen queries. The original dense implementation and this candidate ran in alternating order on the same CPU9, with BLAS/OMP1, under a separate 2 GB cgroup and no swap. A separate build was active on CPUs5–8, so these are preparation timings under that observed environment, not served latency or a billion-scale forecast.

| Order | Original dense oracle | Filtered oracle |
| --- | ---: | ---: |
| Dense then filtered | 3.194346 s | 1.339509 s |
| Filtered then dense | 3.174142 s | 1.366528 s |

Ratio of mean preparation times: **2.353437×**. The filtered oracle computed **7,646,336** eligible document/query pairs out of **80,000,000**, or **9.55792%**.

All 80 top10 ID arrays and all eligibility counts exactly match the immutable pilot truth. The maximum score difference is **8.881784197001252e-16**, or **8 ULPs**. Repeating the original oracle reproduced its truth artifact SHA exactly. Final canonical rescoring had zero difference.

The 4,096-row adversarial fixture includes duplicate vectors, sign changes and equal scores across chunk boundaries. Its IDs/scores are bit-identical to exhaustive canonical scoring with ID tie-breaking. Explicit resume after 1,285 rows produces identical output; changing queries on resume is rejected. Metadata generation also matches the original near uint32/large-ID boundaries. Test-unit memory evidence covers all fixtures and both implementations cumulatively: peak RSS 147,136,512 bytes, peak cgroup 138,158,080 bytes, no OOM or swap. These are not isolated per-implementation memory comparisons.

Full evidence: `oracle-filtered-test-report.json` and its private attempt directory. The candidate is ready for explicit future integration; the current 10M setup remains on the original oracle.
