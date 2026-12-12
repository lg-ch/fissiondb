# NVMe filtering comparison — 2026-12-11

Harness ready for an explicit root-controlled launch; writing these files does
not prepare or run the benchmark. Historical 2026-12-10 proofs stay unchanged.

A is the previously optimized `filtering/native-a2` library, SHA
`96a461c8b749d87157e63d96a4f79789a438195a95336062d251be3af124608a`.
B is a new library supplied by the implementation task. Both expose filter
profile v1. B additionally enables the bounded immutable posting cache at
**1,000,000,000 bytes before context creation**; A has no posting cache. B's
cache remains inside the **same 4,000,000,000-byte total cgroup cap**, rather
than an extra allowance. Query context budget stays at 1,000,000,000 bytes.

## Fixed measurements

- Existing Deep1B NVMe corpus: 1 billion vectors, 96 dimensions.
- `nprobe=2048`, rerank 400, top-10, CPU 5, CPU quota 100%, one search thread,
  swap disabled, a fresh cgroup for every pass.
- ABBA order (`old`, `new`, `new`, `old`), 16 fixed calibration warmups followed
  by the original 64 validation queries per pass. No recalibration or tuning.
- Existing `live-abba-a2/pass{0..3}-{old,new,new,old}` banks are reused. No new
  links, payload copies, sidecars, or full hashes of large runtime payloads.
- Before each opening, retain the previous targeted fsync/DONTNEED/mincore-zero
  cache admission and point-in-time reader guard. Opening and diagnostics are
  outside served latency; their memory belongs to the measured cgroup.
- Exact ordered IDs, float32 score bits, examined entries, bytes and filter
  cardinality must match the historical reference and all four passes.

The 128-case historical panel has 118 distinct canonical predicates. The raw
rows record first occurrence versus repetition from **actual prior searches**.
No validation predicate is compiled or searched before its measured call. A
new predicate can reuse a component posting seen in another predicate: do not
call all first-occurrence rows fully cold. The first call pays actual cold
posting reads. Candidate cache hits, misses, evictions, fallbacks and bytes
read are recorded per query. Warmup rows are retained and summarized alongside
validation-only novelty groups. The scheduled 16+64 calls cover 78 distinct
predicates: 16 first occurrences in warmup, then 62 first occurrences and two
repetitions in validation.

## Binding and launch

`prepare.py` is a one-time read-only runtime binding, to execute only after B
is frozen and root coordinates the run. It reads existing proof files, checks
immutable identities and the 64-byte journals, verifies candidate APIs, and
writes a new proof directory. It does not open a native index. Runtime hashes
are restricted to files at most 1 MiB. Immutable file identities include
mtime/ctime/nlink; only journal mtime/ctime may change on ordinary native
open/close, with journal bytes, SHA, inode, size and nlink still bound.
The 50 GB available-space reserve remains enforced.

Example command inside a fresh, capped preparation service (root supplies the
candidate and proof paths):

```sh
python3 work/production-scale-20261211/nvme-filtering/prepare.py \
  --candidate-library /absolute/frozen/candidate/libfissiondb_anchor.so \
  --candidate-sha256 CANDIDATE_SHA256 \
  --candidate-proof /absolute/frozen/candidate/build.json \
  --output work/production-scale-20261211/nvme-filtering/preparation-a1
```

Then the lightweight coordinator can invoke `campaign.py run --proof …
--output … --unit-prefix fission-deep1b-nvme-20261211-a1`. Name the coordinator
`production-deep1b-nvme-campaign-*`, not `fission-*`, so the reader guard does
not mistake it for another benchmark worker. The coordinator starts four
sequential, individually capped worker services and audits the raw rows after
all services exit. Existing outputs or unit names are refused, never reused.

Only tiny pure tests are run during harness preparation:

```sh
OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 \
  python3 work/production-scale-20261211/nvme-filtering/test_contract.py -v
```

`prepare.py` must be executed as a script, not imported as a module named
`prepare`: the sealed historical helper imports its own same-named helper.
For read-only inspection, load this file under a distinct module name.
