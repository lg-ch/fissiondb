# NVMe a4 follow-on — two B passes with reused A measurements

This harness prepares a **noninterleaved comparison with a reused baseline**.
It is **not ABBA**. It launches only two new candidate B passes, using existing
`live-abba-a2/pass1-new` and `pass2-new` banks. A measurements come from the
closed `nvme-filtering/campaign-a1/pass0-old` and `pass3-old` reports and raw
rows; A is never rerun. Both reused A passes precede both new B passes, so the
comparison cannot control temporal/order effects like an interleaved run.
The original harness, campaign, libraries, and runtime payloads stay untouched.

A is native-a2, SHA
`96a461c8b749d87157e63d96a4f79789a438195a95336062d251be3af124608a`.
Root supplies the frozen a4 candidate library, SHA, and correctness/build
proofs. Both libraries must expose filter profile v1 and frozen-mask stats;
only B exposes posting-cache configuration and cache stats v1, with the same
20-field profile and 12-field cache layouts as a3. B gets a 1,000,000,000-byte cache before context creation,
inside the unchanged 4,000,000,000-byte total memory cap. The query-context
budget remains 1,000,000,000 bytes. B additionally exposes
`anchor_query_experimental_filter_fusion_stats(AnchorQuery*, uint64_t out[8])`:
`version`, `scratch_cap_bytes`, `scratch_peak_bytes`, `fused_groups`,
`fallback_groups`, `array_values_visited`, `bitset_words_visited`, `fusion_ns`.
The getter runs after each successful warmup/validation query, outside served
latency; every row is retained. Version must be 1, scratch cap must be
268,435,456 bytes and observed scratch peak cannot exceed it. Each B pass must
have positive total `fused_groups` over its measured validation queries.
Fallback groups are recorded and aggregated without a blanket failure rule.

## Fixed measurements and evidence

- Existing NVMe Deep1B corpus, 1 billion vectors, 96 dimensions; nprobe 2048,
  rerank 400, top-10, CPU 5, CPU quota 100%, one thread, swap disabled.
- Each B pass gets a fresh capped cgroup and the existing targeted
  fsync/DONTNEED/mincore-zero admission before opening. Sixteen warmups use
  original positions 0–15, then 64 validations use positions 64–127.
- All four existing banks remain bound by metadata identities. No new links,
  payload copies, sidecars, or full hashes of large runtime payloads are made.
  The 50,000,000,000-byte available-space reserve remains enforced.
- Immutable identities include timestamps and link counts. Only journal
  mtime/ctime may change: each journal's 64 bytes, SHA, inode, device, size,
  path, and link count remain bound.
- Audit reconstructs both reused A passes and both new B passes from raw rows:
  ordered IDs, float32 score bits, examined candidates/bytes, filter cardinality,
  and 64-byte journals must match each other and the historical USB reference.
  Memory, closure, score audits, profile v1, and B cache/fusion stats remain checked.
  The audit reports fusion/fallback/query-work/time totals and scratch-peak
  histograms; old A evidence has no fusion diagnostics.
- Actual canonical-predicate history is recorded per search, with no validation
  precompilation or prewarming. The 16+64 sequence has 78 distinct predicates;
  validation has 62 first occurrences and two repetitions. A first predicate
  occurrence may reuse component postings, so it does not imply cold postings.
- Output separates 128 **new B** and 128 **reused A** validation measurements.
  Pooled median/p95 ratios use the reused A baseline and retain that limitation.

## Root-controlled preparation and launch

Do not run preparation until a4 has passed its correctness/regression gates
and the original a3 `nvme-filtering/campaign-a1` is fully closed and audited.
`prepare.py` requires old `state.json` status `complete`, audit status `pass`,
all four successful terminal receipts, and a candidate proof with
`status: "pass"` and `library_sha256` equal to the supplied candidate SHA.
It freezes the reused A reports, raw rows, admission/closure evidence and prior
state/audit hashes into the new contract. It loads library symbols but never
opens a native index. Run this one-time preparation once, then leave all
contract-bound files frozen.

Example commands for root, only after candidate PASS. The supplied candidate
SHA below is not itself a PASS or a frozen harness marker. Preparation is
asynchronous and retains its unit; do not combine `--wait` with
`RemainAfterExit=yes`.

```sh
ROOT=/home/chatelet/.codex/worktrees/0e30/FissionDB
HARNESS="$ROOT/work/production-scale-20261211/nvme-filtering-a4"
FILTERING="$ROOT/work/production-scale-20261211/filtering"
systemd-run --user \
  --unit=production-deep1b-nvme-prepare-20261211-a4.service \
  --property=RemainAfterExit=yes --property=MemoryMax=1000000000 \
  --property=MemorySwapMax=0 --property=WorkingDirectory="$ROOT" \
  --setenv=OPENBLAS_NUM_THREADS=1 --setenv=OMP_NUM_THREADS=1 \
  --setenv=PYTHONUNBUFFERED=1 \
  /usr/bin/python3 "$HARNESS/prepare.py" \
  --candidate-library "$FILTERING/native-a4/libfissiondb_anchor.so" \
  --candidate-sha256 3e841f7642548b5ec8825a4206c16b250f4bf980da8160b568dd8ad0523e62bd \
  --candidate-proof "$FILTERING/native-a4/build.json" \
  --candidate-proof "$FILTERING/ready-a4.json" \
  --candidate-proof "$FILTERING/correctness-a4.json" \
  --candidate-proof "$FILTERING/existing-regression-a4-host/report.json" \
  --candidate-proof "$HARNESS/harness-ready.json" \
  --output "$HARNESS/preparation-a1"

systemctl --user show production-deep1b-nvme-prepare-20261211-a4.service \
  -p MainPID -p SubState -p Result -p ExecMainStatus
```

After preparation has actually finished with MainPID 0, SubState `exited`,
Result `success`, ExecMainStatus 0, and a prepared contract, root may launch:

```sh
systemd-run --user \
  --unit=production-deep1b-nvme-campaign-20261211-a4.service \
  --property=RemainAfterExit=yes --property=MemoryMax=1000000000 \
  --property=MemorySwapMax=0 --property=WorkingDirectory="$ROOT" \
  --setenv=OPENBLAS_NUM_THREADS=1 --setenv=OMP_NUM_THREADS=1 \
  --setenv=PYTHONUNBUFFERED=1 \
  /usr/bin/python3 "$HARNESS/campaign.py" run \
  --proof "$HARNESS/preparation-a1" --output "$HARNESS/campaign-a1" \
  --unit-prefix fission-deep1b-nvme-20261211-a4
```

The coordinator must use `production-deep1b-nvme-campaign-*`, not `fission-*`,
to satisfy the historical reader guard. It starts only `pass1` and `pass2`
worker services. Each worker uses MemoryMax 4e9, MemorySwapMax 0, CPUQuota
100%, taskset CPU 5, and fixed single-thread environment variables. Existing
output directories and worker service names are refused. Failed attempts are
preserved; never blindly replay them. Preparation must execute as a script,
because the sealed helper imports its own module named `prepare`.

Only instant pure tests are run while candidate PASS is pending:

```sh
PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 \
  python3 work/production-scale-20261211/nvme-filtering-a4/test_contract.py -v
```

Writing this harness and running these pure tests does not create a contract,
open the corpus, evict runtime pages, or launch any benchmark job.
