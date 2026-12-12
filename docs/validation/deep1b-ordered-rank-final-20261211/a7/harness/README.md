# NVMe a7 — in-place dense intersection 

New files only; a6/a5/a4/a3 remain frozen. Final a7 native9 targeted tests, COW/failure coverage and38 regressions pass; harness-ready binds all proofs. No runtime preparation, index opening, sidecar copy/hash, cache eviction or benchmark has run during harness development.

Two new B passes use existing banks1/2. Original A0/3 and closed a5 one-core B1/2 are reused as distinct references. Both comparisons are noninterleaved. A7 keeps a6 affinity5,6,7,8/quota400%, whereas references had CPU5/quota100%. Additional a5 keeps the same sidecar, memory budgets and ANN parameters; no same-compute-budget claim against a5/A.

The only new algorithm change since a6 replaces its fresh-output dense AND with optimized in-place CRoaring BITSET intersection, preserving dense output and avoiding a fresh125MB allocation. Lossless BITSET preservation and four-thread rank evaluation are inherited from a6. A comparison with a5/A includes those inherited changes plus CPU budget differences; it cannot isolate the new kernel or parallelism alone. Closed a6 is the direct same-configuration reference for any separately reported follow-up diagnosis.

Rank-filter evaluation uses4 threads; context/ANN/residual stay1 thread. Fixed nprobe2048/rerank400/top10; total cgroup4e9 bytes; query budget2.5e9 inclusive of index-owned ordered-rank mapping; shared cap1.5e9; posting cache268435456 bytes; reserve48e9. Reuse sealed a5 sidecar and builder SHA/identities without another full hash or copy. Existing16 warmups/64 validations; no validation prewarming or ANN tuning.

After sidecar attachment, before context creation: anchor_index_experimental_ordered_rank_threads(index,4), return0/-1; getter must return4. Per-query parallel stats are version1,configured_threads,actual_max_threads,blocks_evaluated; nonempty queries must observe4 actual threads. OMP_DYNAMIC=FALSE,OMP_THREAD_LIMIT4,OMP_NUM_THREADS1; rank implementation uses explicit num_threads4. Existing stats12 unchanged; logical_plane_bytes_upper_bound is a logical scan upper bound, not physical IO.

Opening/sidecar verification and thread configuration precede served timers, remain inside cgroup accounting and are reported separately. Source signatures, candidate IDs/FP32 scores/work/cardinality/journal content and all previous memory/admission checks remain required.

Root owns launch. Exact commands below use the sealed candidate. Never combine --wait with RemainAfterExit=yes.

## Root-controlled commands after PASS and harness seal

```sh
ROOT=/home/chatelet/.codex/worktrees/0e30/FissionDB
HARNESS="$ROOT/work/production-scale-20261211/nvme-filtering-a7"
FILTERING="$ROOT/work/production-scale-20261211/filtering"
systemd-run --user --unit=production-deep1b-nvme-prepare-20261211-a7.service --property=RemainAfterExit=yes --property=MemoryMax=1000000000 --property=MemorySwapMax=0 --property=WorkingDirectory="$ROOT" --setenv=OPENBLAS_NUM_THREADS=1 --setenv=OMP_NUM_THREADS=1 --setenv=PYTHONUNBUFFERED=1 /usr/bin/python3 "$HARNESS/prepare.py" --candidate-library "$FILTERING/native-a7/libfissiondb_anchor.so" --candidate-sha256 b563bc9255c2ae755280beb7cebc60bdb9947b68693df172dda90b477fae9139 --candidate-proof "$FILTERING/native-a7/build.json" --candidate-proof "$FILTERING/ready-a7.json" --candidate-proof "$FILTERING/correctness-a7.json" --candidate-proof "$FILTERING/existing-regression-a7-host/report.json" --candidate-proof "$FILTERING/builder-a5/report.json" --candidate-proof "$FILTERING/builder-terminal-a5.json" --candidate-proof "$HARNESS/harness-ready.json" --output "$HARNESS/preparation-a1"
systemctl --user show production-deep1b-nvme-prepare-20261211-a7.service -p MainPID -p SubState -p Result -p ExecMainStatus
```

Only after preparation PID0/exited/success/0 and contract prepared:

```sh
systemd-run --user --unit=production-deep1b-nvme-campaign-20261211-a7.service --property=RemainAfterExit=yes --property=MemoryMax=1000000000 --property=MemorySwapMax=0 --property=WorkingDirectory="$ROOT" --setenv=OPENBLAS_NUM_THREADS=1 --setenv=OMP_NUM_THREADS=1 --setenv=PYTHONUNBUFFERED=1 /usr/bin/python3 "$HARNESS/campaign.py" run --proof "$HARNESS/preparation-a1" --output "$HARNESS/campaign-a1" --unit-prefix fission-deep1b-nvme-20261211-a7
```

Workers receive affinity5,6,7,8, quota400%, OMP_DYNAMIC=FALSE and OMP_THREAD_LIMIT4. The lightweight preparation/coordinator remain1GB; no --wait with RemainAfterExit. No changes after the preparation contract is created.
