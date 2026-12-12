# NVMe a5 ordered-rank follow-on

Two new B passes use existing banks 1/2. A0/3 from the closed a3 campaign are reused and re-audited. This is a **noninterleaved reused-baseline comparison, not ABBA**; temporal/order effects remain. No prior harness or runtime payload is changed.

Fixed scope: 1 billion DEEP96 vectors on NVMe, probes2048/rerank400/top10, CPU5 with one CPU and thread, 4,000,000,000-byte total cgroup, no swap. Each pass has 16 fixed calibration warmups then64 validations. No validation predicate prewarming. There are128 new B measurements and128 reused A measurements on64 distinct validation queries.

B changes posting cache to268,435,456 bytes and query budget to2,500,000,000 bytes inclusive of index-owned ordered-rank mapping. Before context creation, `anchor_index_experimental_ordered_rank(index,path,1_500_000_000)` attaches the sealed read-only sidecar;0 means success,-1 failure,NULL disables. Native opening fully validates the mmap and counts it in index_bytes. Existing fusion scratch remains268,435,456 bytes. Total cgroup includes every allocation, mmap/file cache, opening and audit; no concurrent-client guarantee is implied.

`opening.json` separates index opening, ordered-rank load/verification, and total opening. These times are outside served latency but inside measured cgroup accounting. Sidecar joins targeted fsync/DONTNEED/mincore-zero and reader admission. Builder report supplies full SHA/source fingerprints and output/source identities; measurement preparation verifies identities without another full sidecar hash. New a5 alone uses a48,000,000,000-byte disk reserve to admit the new1.25GB sidecar; old50GB admission proofs remain unchanged.

The getter `anchor_query_experimental_ordered_rank_stats(query,out[12])` runs after each successful query, outside the served timer. Fields are version1,shared_bytes,eligible_groups,accelerated_groups,fallback_groups,blocks_scanned,logical_plane_bytes_upper_bound,compile_ns,evaluate_ns,predicate_cardinality,open_verify_ns,intervals_before_merge. Counters reset per query; shared_bytes/open_verify_ns describe index-owned state. An unattached index yields zero counters with version1. This campaign requires an attached mapping and positive measured accelerated_groups. Zero fusion groups are permitted; all fallback counts are retained. `logical_plane_bytes_upper_bound` is a logical scan upper bound including presence-only scans, **not actual physical bytes touched or NVMe IO**. Opening verification, compile and evaluate timings stay separate; encompassing profiles must not be added as independent costs.

Exact IDs, FP32 score bits, candidate entries/vector bytes, cardinalities and64-byte journal contents must match the reused A and historical reference. First predicate occurrence is distinguished from posting-cache misses. Source payload identities stay immutable; only journal mtime/ctime may change while exact64-byte content/inode/size/link count are bound.

## Root-controlled launch

Native final SHA is33fea6062cb5d3b907de01bcb0bf8b0e3cb1888d4183c9902d87f44f5f41a7e3. Builder sidecar SHA isd01ba137133068896f71c3162ce8e6420085cce709e67b279eeab6a0b7b2cf83. Correctness, final38 regressions and builder verification must all be PASS; harness-ready binds their proofs. No preparation or job was launched while writing this harness.

```sh
ROOT=/home/chatelet/.codex/worktrees/0e30/FissionDB
HARNESS="$ROOT/work/production-scale-20261211/nvme-filtering-a5"
FILTERING="$ROOT/work/production-scale-20261211/filtering"
systemd-run --user --unit=production-deep1b-nvme-prepare-20261211-a5.service --property=RemainAfterExit=yes --property=MemoryMax=1000000000 --property=MemorySwapMax=0 --property=WorkingDirectory="$ROOT" --setenv=OPENBLAS_NUM_THREADS=1 --setenv=OMP_NUM_THREADS=1 --setenv=PYTHONUNBUFFERED=1 /usr/bin/python3 "$HARNESS/prepare.py" --candidate-library "$FILTERING/native-a5/libfissiondb_anchor.so" --candidate-sha256 33fea6062cb5d3b907de01bcb0bf8b0e3cb1888d4183c9902d87f44f5f41a7e3 --candidate-proof "$FILTERING/native-a5/build.json" --candidate-proof "$FILTERING/ready-a5.json" --candidate-proof "$FILTERING/correctness-a5.json" --candidate-proof "$FILTERING/existing-regression-a5-final-host/report.json" --candidate-proof "$FILTERING/builder-a5/report.json" --candidate-proof "$FILTERING/builder-terminal-a5.json" --candidate-proof "$HARNESS/harness-ready.json" --output "$HARNESS/preparation-a1"
systemctl --user show production-deep1b-nvme-prepare-20261211-a5.service -p MainPID -p SubState -p Result -p ExecMainStatus
```

Only after MainPID0/SubStateexited/Resultsuccess/ExecMainStatus0 and prepared contract:

```sh
systemd-run --user --unit=production-deep1b-nvme-campaign-20261211-a5.service --property=RemainAfterExit=yes --property=MemoryMax=1000000000 --property=MemorySwapMax=0 --property=WorkingDirectory="$ROOT" --setenv=OPENBLAS_NUM_THREADS=1 --setenv=OMP_NUM_THREADS=1 --setenv=PYTHONUNBUFFERED=1 /usr/bin/python3 "$HARNESS/campaign.py" run --proof "$HARNESS/preparation-a1" --output "$HARNESS/campaign-a1" --unit-prefix fission-deep1b-nvme-20261211-a5
```

No `--wait` with `RemainAfterExit=yes`. Worker cgroups use4GB/oneCPU; preparation/coordinator use1GB. Existing outputs/units are refused. Root owns launch and preserves failed attempts.
