# Experimental graph routing for representative assignment

This prototype accelerates the **two-cell assignment during ingestion**. It
borrows the existing int8 representatives and their scales, builds a geometric
hierarchy over a bounded neighbor graph, then scores visited representatives
with the same integer dot/scaling rule as the exhaustive reference. It stores no
extra vector copy. Two implicit sequential links keep the base layer reachable.

This branch does **not** enable approximate routing in the normal product build.
The graph-enabled engine is a separate library compiled with explicit flags.
Search still scans the representatives normally; contiguous slots, O_DIRECT,
residual coding and exact reranking use their existing paths. Approximate cell
assignment can affect the document layout and final recall: this is experimental,
not a demonstrated 400M-document build optimization yet.

## Measurements on GB10, 2026-10-25

All routing measurements use one CPU17 thread (ARM part D85, 3.9GHz maximum),
512 distinct independent query embeddings in 768 dimensions, each repeated twice.
Timings include Python/ctypes call overhead. Other development work could be
active, so these are preliminary isolated-component timings, not a dedicated
host benchmark. The two measures of quality are representative top-1 agreement
and exact agreement of **both** selected cells; neither is document recall@10.

### Actual representatives from the existing 10M collection

18,320 real published fission representatives, graph degree16/build-ef128:

| Search ef | Same top1 | Same two cells | p50 routing | Exhaustive p50 |
|---:|---:|---:|---:|---:|
| 128 | 99.22% | 99.02% | 0.0517 ms | 0.2628 ms |
| 256 | 99.61% | 99.61% | 0.0972 ms | 0.2628 ms |
| 512 | 100% | 100% | 0.1893 ms | 0.2628 ms |

The graph occupies 1.342 MB, plus separate 0.366 MB construction and query
workspaces. Building it takes 1.18 seconds. The original checkpoint is read
without opening or modifying the collection.

### 500,000 sampled raw vectors as a representative proxy

The first 500,000 raw vectors from the Qdrant/FineWeb 50M source are quantized to
int8 representatives. **These are not 500,000 centers created by fission**, and
this is not an ingestion of 400M documents. The sample tests routing scale and
clustered real-vector geometry; it cannot replace a full large-build validation.

Degree32/build-ef192:

| Search ef | Same top1 | Same two cells | p50 routing | Exhaustive p50 |
|---:|---:|---:|---:|---:|
| 128 | 96.29% | 92.19% | 0.381 ms | 12.187 ms |
| 256 | 98.24% | 94.92% | 0.701 ms | 12.187 ms |
| 512 | 99.22% | 97.46% | 1.314 ms | 12.187 ms |

At ef512 this is a **9.28x assignment-routing speedup**, averaging about 10,697
representative evaluations instead of 500,000. It is not a 9.28x end-to-end build
speedup. Graph construction itself takes 370.28 seconds on one thread.

The graph allocation is **70,769,920 bytes**. The standalone driver keeps a
10,000,048-byte builder workspace and another equally sized query workspace,
in addition to 386,000,000 borrowed representative/scale bytes. These figures
are allocations, not a complete RSS guarantee. The engine reuses builder scratch
for ingestion worker0 and allocates one scratch per additional ingestion worker.

A degree16/build-ef128 graph is cheaper (36.635 MB, build128.33 seconds), but
underperforms on this proxy: even at ef2048 only 93.95% of both-cell choices
match, versus 97.46% for degree32/ef512. The 16-neighbor memory estimate alone
is not a reason to choose it. Neither profile establishes the required document
recall at hundreds of millions of rows.

### Small end-to-end build and document recall

A separate ABBA experiment builds 32,768 real 768d vectors four times, with
128 independent queries and exhaustive float64 cosine GT on exactly this prefix.
It uses one foreground ingestion thread plus the fission worker on CPUs 16/17,
128-row commits, capacity 64 to force many fissions, max 4,096 cells, query rerank400.
The experiment **forces graph activation at 64 centers**, degree16/build-ef128/
search-ef128, to exercise it on a small corpus. It does not use the normal 4,096
activation gate. Sources and reference collections are not modified.

| Build mode | Mean build time | Mean ingestion rate | Recall,512 probes | Recall,1536 probes |
|---|---:|---:|---:|---:|
| Exhaustive assignment | 2.229 s | 14,703 vectors/s | 98.5938% | 99.8828% |
| Graph assignment | 2.839 s | 11,541 vectors/s | 98.7109% | 99.8828% |

The graph is **slower on the small build**. The small recall differences are not
evidence of improved recall: asynchronous fission timing changes layouts between
runs, and the two exhaustive builds also differ. Query medians at 512 probes stay
around 5.54–5.56 ms. This motivated a provisional minimum of4096 representatives
before graph allocation/activation. The exact crossover still needs measurement.

### Resuming the real 10M index: completed comparison

On 2026-10-25, the same 10,000,000-row / 768d checkpoint (18,320 cells) was
resumed with 50,000 new corpus vectors. Degree32/build-ef192/search-ef512 was
compared with the exhaustive router, under 2GB memory and no swap, with one
ingestion thread plus the background fission worker on CPUs16/17. Each run had
its own copy; all four valid runs finished with 10,050,000 rows and 18,408 cells.
The recovered campaign order was graph / exhaustive / graph / exhaustive.

| Measurement | Exhaustive (runs2/4) | Graph (runs1/3) |
|---|---:|---:|
| Mean ingestion time, including final split drain | 24.268 s | 20.500 s |
| Throughput: total appended / total ingestion time | 2,060.35 vectors/s | 2,439.06 vectors/s |
| Individual run throughput | 2,046 / 2,075 vectors/s | 2,468 / 2,411 vectors/s |
| First batch (includes lazy graph build) | 0.134–0.141 s | 3.102–3.211 s |
| Recall@10, 1024 probes / rerank400 | 95.8398% | 95.8398% |
| Recall@10, 1536 probes / rerank400 | 96.9531% | 96.9531% |
| Maximum sampled RSS during ingestion | 228.59 MB | 272.08 MB |
| Maximum sampled RSS across all phases | 244.85 MB | 287.26 MB |

Two repetitions per mode measure **18.38% more ingestion throughput**, or
**15.53% less elapsed ingestion time**, including the initial graph construction and
the final fission drain. Copying and opening are excluded. The graph accounts
for 48,474,232 extra allocated bytes (capacity300,000), routes all50,000 rows
without exhaustive fallback, and evaluates about3131 representatives per row.
All four runs enforce the 2GB cgroup cap and report no OOM or swap. The cgroup
peak reaches this cap in both modes, including filesystem cache; the smaller
process RSS figures are not a claim that the whole workload uses only that RAM.

Initial IDs/scores/candidate counts match exactly. After ingestion, all512 query
result ID sets, per-ID scores and recall values match across all four runs at
each probe count; one tied result's order differs in run2. Candidate counts are
slightly different between modes (at most1167 of roughly1.7M), as assignment and
asynchronous fission can change layouts. All64 sampled new-document self-queries find
the inserted document. Ground truth contains only23 new-document neighbors
among5120 final top10 positions, so this is limited evidence for long-term
assignment quality; it does not validate a 400M rebuild.

The original run0 timing is excluded because a manual pause
overlapped ingestion. Another attempt stopped before insertion when a competing
benchmark appeared. The revised driver waits outside timing windows and marks
ingestion interference explicitly. The valid runs report no such interference;
two overlapping search measurements in run2 were discarded and repeated. For
run4, explicit inter-task coordination froze the text benchmark during opening,
about157 seconds before ingestion. The older process heuristic missed Python's
`-u` flag; the future-run guard now recognizes flags and systemd freezes, with
four focused regression tests. It remains a heuristic, not a host-wide lock.

Search latency varies: at1536 probes graph p50 is59.00/59.99ms, exhaustive
70.52/58.90ms; at1024 it is40.91/41.45ms versus48.25/40.96ms. The query algorithm
is unchanged, so these variations are not evidence of a graph-induced retrieval
speedup. Per-run p95 values and discarded samples are retained in the reports.

The measured runner source is preserved as `runner-measured.py`. Run4's original
report hashes a coordination-only source edit made after its process started;
`final-summary.json` records this provenance limitation and the actual loaded
source hash. Native library hashes match within each mode throughout the test.

[Raw reports and per-query evidence](../../docs/validation/ingest-graph-resume-20261025/).

## Engine lifecycle and limits

- Only ingestion assignment changes in the experimental engine. A new daughter
  joins the graph and the moved parent is repaired after fission publication.
- Graph mutations and append routing share `publish_mutex`. Repair runs after
  releasing the live write lock, allowing searches to continue; ingestion can
  wait for this maintenance. Existing split timers exclude the repair interval.
- A small collection or graph allocation failure uses the exhaustive scan.
  Diagnostic counters distinguish graph versus exhaustive assignments.
- Reallocation of the representative arrays rebinds their borrowed pointers.
  Graph state is discarded on compaction/rebuild and lazily rebuilt on reopen.
- The journal and checkpoint formats are unchanged. The graph is not persisted.
  Recovery of an unclosed tail may create different derived assignments because
  it reconstructs the graph from the checkpoint rather than storing its exact
  historical edges. Durable document recovery is tested; ANN recall across this
  recovery path at large scale is not established.
- Graph arrays and each workspace reserve `max_cells`, not just the current
  number of cells. Scratch scales with both that bound and ingestion threads:
  approximately 20 bytes * max_cells per worker in this first prototype.
  `fission_stats.owned_bytes` includes graph/scratch allocations. Existing query
  context budgets do not enforce all live metadata allocations; use a process
  cgroup to enforce total RAM.
- No x86 performance measurements, 400M rebuild, concurrent-QPS validation or
  production-default change is included in these results.

## Reproduce

Build a separate engine library with an explicit experimental profile:

```sh
PYTHONPATH=experiments/ingest_graph python3 - <<'PY'
from router import compile_engine
compile_engine('build/ingest-graph/graph-m32-ef512.so', ef=512,
               degree=32, build_ef=192, min_cells=4096)
PY
```

Set `FISSIONDB_ANCHOR_LIBRARY` to its absolute path before importing `fissiondb`.
Use a new temporary collection for experiments. The `make product` library
remains exhaustive. Enabling the macro manually also requires rebuilding from
source; changing flags while reusing existing object files is insufficient.

### Resume an existing live index: ABBA

`resume_benchmark.py --output /new/experiment` reads `config.json` there. It
compiles both libraries with identical compiler options (the scan build omits
the graph macros), holds a read-open flock on the reference collection, and
uses independent full copies in scan/graph/graph/scan order. Only its own copy
is removed between completed runs. The checkpoint's file identities and XXH64
are rebound to the copy; its cell payload remains byte-identical. Source size,
inode and modification times are checked after copying and after every run.

The 10M resume campaign uses 50,000 new source vectors, 256-row durable batches,
one ingestion thread and the background fission worker on CPUs16/17. Each
measurement gets a fresh 2GB user-systemd cgroup with swap disabled. Copying,
compilation and ground-truth preparation happen outside that measurement cgroup.
The initial graph build remains included in ingestion time and is also visible
in the first batch timing. The final split drain is measured separately.

Search runs before and after ingestion, without a simultaneous query workload:
64 initial queries check identical IDs/scores/candidate counts between copies;
512 final queries measure recall and latency at 1024/1536 probes and rerank400.
Direct code reads must remain bounded by the selected-cell count. Ground truth
merges the existing exhaustive old top100 with a float64 exhaustive scan of
the added vectors, rescoring old candidates in float64. This relies on the old
top100 being complete; it is not a new brute-force scan of the entire 10M base.
Additional self-queries check visibility of newly inserted documents.

Per-run reports retain full query results, graph counters, RSS sampling, cgroup
peak and OOM counters. Before timing, workers wait for competing Python benchmarks
to finish. Queries overlapping a detected benchmark are discarded and repeated;
contention detected during insertion/drain invalidates the ingestion timing
without silently subtracting the delay. Initial IDs, scores and candidate counts
must agree between copies. The last working copy is retained. This small tail
experiment cannot establish build quality or speed at 400M documents.

Standalone read-only routing comparison:

```sh
python3 experiments/ingest_graph/benchmark.py \
  --collection /path/to/collection --queries /path/to/queries.npy \
  --output /new/output/directory --degree 32 --build-ef 192 --ef 128 256 512
```

To run the sampled-vector proxy, additionally pass `--sample-source` (f16bin,
u32 row count and dimension, then row-major f16) and `--sample-count 500000`.
The small end-to-end driver uses paths to this DGX's existing Qdrant source and
requires a separately compiled degree16/ef128/min64 library at the path inside
`ingestion_benchmark.py`.

Validation covers all supported prototype widths, exact graph traversal against
an independent integer reference, ties, incremental insertion, parent repair,
separate parallel workspaces, two successive vector populations, live search
while appending, updates/deletes, compaction, closed reopen and an unclosed tail.
Both degree16/ef128 and degree32/ef512 engine profiles are tested.
The 46 selected regression cases pass, including both graph profiles and the
existing contiguous-IO/concurrency/center-width contracts. AddressSanitizer and
UBSan also pass the standalone add/query/repair stress case in `sanitize.c`:

```sh
cc -O1 -g -fsanitize=address,undefined -fno-omit-frame-pointer \
  experiments/ingest_graph/sanitize.c -o /tmp/router-sanitize -lm
ASAN_OPTIONS=detect_leaks=1 /tmp/router-sanitize
```

[Raw routing and end-to-end results](../../docs/validation/ingest-graph-20261025/)
