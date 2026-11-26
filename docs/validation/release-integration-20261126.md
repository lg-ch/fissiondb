# Release integration qualification — 2026-11-26

This record covers the development package on the ARM64 GB10 host. It records
local correctness, installation checks and the retained 113M vector regression,
not a stable-release announcement or an x86 qualification. No package or image
was published. The source checkout contained integration changes; the artifact
hashes below identify the tested build independently of a later commit.

## Integrated code

The retained cascade lives in `src/cascade` with packaged Python adapters.
Installed queries load native libraries rather than compiling code or importing
the experiments directory. The integrated surface includes:

- Mapped `Collection` creation, typed scalar metadata, bounded live mutations,
  publication, replacement/deletion semantics and shared query sessions.
- Dimensions 1–1024 with native-width representatives and dimension-selected
  residual encoding. Dimension fixtures establish correctness, not a universal
  recall default.
- Manual offline consolidation into an independent base, preserving stable IDs,
  exact stored vectors, revisions and operation receipts; verified complete
  snapshots and restoration, including pending mutations.
- Parameterized queries and a local console with typed CRUD, resource totals,
  index-name patterns and explicit physical-deletion previews.
- Local multi-index BM25 using common corpus statistics before pruning, dense
  score reduction and one RRF over the combined branch windows for hybrid
  queries. Each index snapshot remains fixed during a request.

See the [collection guide](../Collections.md) and
[release checklist](../release-roadmap.md) for operational limits.

## Source-checkout tests

The file-log summaries below were read after completion. The latest candidate
restores the specialized 1024d scoring path with inlined dot products, selects
the TQ1/TQ2/TQ4 scanner once per cell, aligns vector-library compiler flags with
the Make build, and adds the restoration-manifest guard.
Earlier suite results are labeled separately;
they must not be presented as reruns of the corrected candidate. Suites and
reruns can overlap; their counts must not be summed as distinct tests.

| Scope | Result | Runtime | Local evidence |
|---|---|---:|---|
| Latest compiler-aligned candidate, general native/Python suite | 744 passed, 10 skipped | 119.69 s | [Archived final test log](release-integration-20261126/logs/fission-release-cflags-tests.log) |
| Collection, snapshot and consolidation with restoration guard | 46 passed | 3.34 s | [Restoration checks](release-integration-20261126/logs/fission-restore-atomic-tests.log) |
| Hardened release comparison checker, separate focused suite | 40 passed | 0.52 s | [Checker test log](release-integration-20261126/logs/fission-release-gate-tests.log) |
| Kernel checks with inherited Python compiler flags | 24 passed | 7.60 s | [Inherited-flags log](release-integration-20261126/logs/fission-kernel-python-flags.log) |
| Kernel checks with aligned vector compiler flags | 24 passed | 7.60 s | [Aligned-flags log](release-integration-20261126/logs/fission-kernel-python-strict-overflow.log) |
| Previous cell-scanner candidate, before compiler-flag alignment | 744 passed, 9 skipped | 124.59 s | `/tmp/fission-release-cell-tests.log` |
| Cell-scanner dimension/top-k checks | 61 passed | 31.92 s | `/tmp/fission-score-cell-dimensions-topk-tests.log` |
| Cell-scanner kernel checks, including two opt-in CPU microchecks | 23 passed | 5.98 s | `/tmp/fission-score-cell-kernel-tests.log` |
| Cell-scanner prefix-page/category-IO checks | 49 passed | 22.82 s | `/tmp/fission-score-cell-pages-category-tests.log` |
| Intermediate specialized candidate, before per-cell scanner selection | 732 passed, 8 skipped | 131.66 s | `/tmp/fission-release-finalized-tests.log` |
| Earlier general suite, before scoring specialization | 720 passed, 7 skipped | 118.63 s | `/tmp/fission-release-all-tests-final.log` |
| Earlier cascade integration suite, before scoring specialization | 205 passed | 54.88 s | `/tmp/fission-release-cascade-tests.log` |
| Native/global BM25 after SQLite correction, before scoring specialization | 89 passed | 6.95 s | `/tmp/fission-bmw-sqlite-compat-tests.log` |

The latest suite's ten skips are seven x86 integer/float SIMD checks on the
ARM host and three explicitly opt-in CPU throughput checks. The x86 checks remain
unverified here. Source tests cover mappings, query validation,
collections, consolidation, snapshots, console routes, typed metadata and
multi-index execution. Correctness fixtures do not establish QPS or memory
usage for a large combined workload.
The 133 earlier targeted checks overlap the general suite. The three skipped
throughput checks passed in each separate 24-test compiler-profile run; they
are not x86 results. The profile logs retain the dot-product, score/heap and
routed-weight checksums and timings, separately from full retrieval validation.

The earlier per-cell kernel log records 1,048,576 prefix dot products per pass: 3.407 ms
for the historical kernel versus 3.391 ms for the new kernel, ratio 0.995. The
complete scanner plus a 4,000-entry heap over 1,048,576 candidates measured
6.490 versus 6.603 ms, ratio 1.017. These CPU5 microchecks use `noipa` boundaries
to avoid artificial compiler specialization. They do not replace the full
retrieval A/B/B/A comparison or qualify disk IO and tail latency.

Compact logs, four cflags pass reports, activity evidence and the three failed
predecessor comparison reports are retained under
[`release-integration-20261126/`](release-integration-20261126/evidence-index.json).
Predecessor failures are preserved as superseded evidence, not relabeled as
successful final qualification. The final artifact inventory identifies the
rebuilt console assets separately from the retained pre-console-fix inventory.
The committed implementation is `a5c41d4`; this evidence record was completed
after its source archive was built.

## Source archive and installed ARM wheel

The final source archive includes the specialized 1024d path, per-cell
TQ1/TQ2/TQ4 scanner selection, aligned vector compiler flags, restoration guard
and console-only corrections. The wheel was built from this source archive
and installed into `/tmp/fission-release-installed`. Component, lifecycle and
HTTP checks passed outside the checkout using the installed package.
This report was updated after the archive was built: its latest evidence text
need not match the documentation captured inside that archive.

| Artifact | Identity |
|---|---|
| Source archive | `fissiondb-0.3.0.dev0.tar.gz`, 833,313 bytes |
| Source archive SHA-256 | `df99dc5506c10e0157cc8613ad3bf302aab43d95100f0c3502b9074d7f906000` |
| Wheel | `fissiondb-0.3.0.dev0-cp312-cp312-linux_aarch64.whl`, 7,007,543 bytes |
| Wheel SHA-256 | `d4e61f9b0fece01ce72d7652e803e993d5b64832e9a502c8faadbcfc3b63d04f` |

The artifacts and inventory are retained in
`work/release-20261126/artifacts-final/`. The checked-in
[final inventory](release-integration-20261126/artifact-inventory-final.json)
records 72 runtime source files and six build definitions whose archive contents
match the checkout, plus 33 packaged Python/asset files matching the wheel.
The regression-checker test also matches its archived source. Build and install
logs are retained in the [evidence index](release-integration-20261126/evidence-index.json);
the [installed smoke log](release-integration-20261126/logs/fission-release-final-installed-smoke.log)
contains all three successful checks.

The final cascade library has SHA-256
`c5ab9b73131b9f9029954510a92986b2fb4dff5b6753e8c3ae89d257e1d3cf1f`.
It is not byte-identical as a complete file to the earlier measured library.
The [runtime-equivalence record](release-integration-20261126/final-runtime-equivalence.json)
compares all ten native libraries: every allocated ELF section retains the same
name, type, flags, address, size and content hash except `.note.gnu.build-id`.
All Python runtime files are byte-identical. API and HTTP checks were repeated
after rebuilding the browser-only fixes; the 113M benchmark below uses the
previous build with equivalent executable code/data. This distinction is not
a claim of a second performance run.

The [pre-console-fix inventory](release-integration-20261126/artifact-inventory-pre-console-fixes.json)
and earlier per-cell artifacts in `work/release-20261126/artifacts-cell/` remain
superseded evidence. Sharing a development version and filename does not make
their hashes interchangeable with the final artifacts.

The installed checks passed:

- [Component inventory](../../tests/check_installed_components.py): anchor and
  BM25 libraries, console assets and all eight cascade variants — 32/32, 64/64,
  128/128, 256/256, 128/512, 256/512, 384/512 and 512/512 prefix/total bits.
- [API lifecycle](../../tests/installed_smoke.py): 768d typed creation, durable
  upsert/publication, hybrid query, replacement, reopen, consolidation, pending
  deletion, snapshot/restore and publication after restore.
- [HTTP console](../../tests/installed_console_smoke.py): served packaged
  assets, created two 768d collections, queried a hybrid index pattern with
  common BM25 statistics and exact metadata, inspected documents/resources and
  unloaded both indexes. The int64 maximum `9223372036854775807` remained
  distinguishable from its neighboring value.

These ARM binaries require ARMv8.2-A with dot-product and FP16 instructions.
The Linux ARM64 wheel tag alone does not imply compatibility with older ARM
CPUs or every Linux C-library/runtime version. Native system dependencies are
still required outside the container.

## ARM Docker runtime

The final locally tested image uses tag
`fissiondb:release-validation-20261126`. That tag was reused during development;
identify this tested build by its immutable ID:

```text
sha256:75a46945086c2378c53145191e9b00bc9fbfeb68189dace49dde2a8bd2b65f5c
```

The image builds its wheel within `python:3.11-slim-bookworm`; it is distinct
from the CPython 3.12 wheel above. It passed the component, API lifecycle and
HTTP console smoke checks with:

- A 1,000,000,000-byte total memory limit and no swap.
- `--network none`; the HTTP test used loopback inside the container.
- The explicit default-deny seccomp profile extended only with
  `io_uring_setup`, `io_uring_enter` and `io_uring_register` as described in
  [operations](../OPERATIONS.md#memory-and-docker).
- Packaged libraries/assets loaded from
  `/usr/local/lib/python3.11/site-packages/fissiondb`.

The [final smoke output](release-integration-20261126/logs/fission-release-docker-smoke-final.log)
contains `"installed_smoke": "passed"`, `"native_variants": 8` and
`"installed_console_smoke": "passed"`, with the exact int64 maximum and two
768d collections. The immutable image ID is recorded in the
[final build log](release-integration-20261126/logs/fission-release-docker-build-final.log.gz)
and final artifact inventory. Earlier image IDs and successful smoke checks
qualify preceding candidates only.

This establishes that the small fixture runs under that limit. It does not
measure a memory peak for a large corpus, host port forwarding, storage
throughput or x86 compatibility. The container continues to default to the
legacy `fissiondb-serve` entry point; the mapped-console launch explicitly uses
`--entrypoint fissiondb-console`, as shown in the collection guide.

### Failures found and corrected

The first Docker build reused host-generated `.o` files copied in its build
context. Those objects referenced newer glibc symbols such as
`__isoc23_strtol`, which Bookworm could not resolve. `.dockerignore` now excludes
compiled objects, shared libraries and Python caches so the image rebuilds
native objects in its own toolchain. The initial failed build is retained in
`/tmp/fission-release-docker-build.log`.

The next runtime check failed to load the BM25 library because
`sqlite3_is_interrupted` is unavailable with SQLite 3.40 headers/runtime.
A runtime version check alone had still emitted an unresolved direct symbol.
The native code now compiles that optional API use only when the headers expose
it, retaining the runtime version check for newer builds. The 89-test lexical
suite and the rebuilt container smoke passed after this correction. The failed
load is retained in `/tmp/fission-release-docker-smoke.log`.

An intermediate HTTP harness also refused a clean container's system install
because it required a virtual environment. Its explicit
`--allow-system-install` option now allows that container-only check while
still verifying that the package resides under the interpreter prefix.
The final successful log supersedes the failed intermediate harness run.

## MS MARCO 113M regression — passed on the installed ARM engine

The final `abba-cflags` campaign passed the unchanged regression gate. It used
600 distinct exact-GT validation queries, each repeated twice per engine, in
old/new/new/old order. All four passes preserved every historical result ID,
exact score and all eight IO/candidate counters. Recall@10 was **95.9167%**.

| Engine | Median | p95 | Mean scoring | CPU/query | Peak RSS | Peak total cgroup |
|---|---:|---:|---:|---:|---:|---:|
| Previous shared-session engine | 44.134 ms | 49.960 ms | 19.743 ms | 33.774 ms | 516.04 MB | 731.91 MB |
| Installed integrated engine | **44.245 ms** | **49.501 ms** | **19.900 ms** | **34.055 ms** | **515.82 MB** | **731.37 MB** |

These pooled medians/p95 include 1,200 observations per engine, representing
600 distinct queries. The comparison uses nearest-rank p95; individual pass
reports use NumPy's interpolated percentile. MB denotes decimal megabytes.
CPU/query includes opening and the Python harness; search latency excludes
opening. Memory peaks include opening and the cgroup includes charged file cache.
No OOM, memory-limit event or swap use occurred. The integrated engine changed
median latency by +0.25%, scoring by +0.80% and CPU/query by +0.83%; p95 changed
by -0.92%. These small differences do not establish a speedup.

| Pass | Median | p95 | Opening, separate from retrieval |
|---|---:|---:|---:|
| Old A | 44.044 ms | 50.121 ms | 0.364 s |
| New A | 44.170 ms | 49.583 ms | 0.426 s |
| New B | 44.338 ms | 49.162 ms | 0.425 s |
| Old B | 44.215 ms | 49.724 ms | 0.353 s |

The measured new library SHA-256 is
`be6e3dc5d3cea642fbddc57d83696fcd876cc6d36a32f2f7aac8aab1a690bc1d`;
the old library is
`5a4f8af4ab62b8c61b04736f1afc7d32f73e134f978cd98e552d0f175bb4f331`.
After correcting two browser-only issues, the final wheel was rebuilt. Its
cascade library is `c5ab9b73131b9f9029954510a92986b2fb4dff5b6753e8c3ae89d257e1d3cf1f`.
All ten rebuilt native libraries retain identical allocated code/data sections
(including addresses, sizes and relocation data), except their GNU build-ID
notes; every Python runtime file is byte-identical. The differing binary hashes
therefore do not denote a new engine implementation. The final package's API
and HTTP smoke checks were repeated; the benchmark was not repeated after the
browser-only fixes. The archived artifact-equivalence evidence records this
distinction explicitly.
The reports and [comparison](release-integration-20261126/abba-cflags/comparison.json)
pin inputs, libraries, order, per-pass cgroup state and memory. Raw query rows
and host samples remain in `work/release-20261126/abba-cflags/`; the checked-in
provenance record contains their hashes.

Native allocation counters reported 233,969,992 shared bytes and 16,777,648
private bytes for one session. These counters do not include all process,
opening or system-cache memory and must not replace the measured peaks above.
Per query, the workload averaged 1,845,178 prefix candidates, 4,000 suffix
candidates and 400 exact reranks. Reads averaged 1,353.07 prefix, 1,064.92 suffix
and 400 rerank operations, totaling 78.71 MB. These work counts were identical
to the historical reference; the result was not obtained by reducing recall,
candidates or IO.

### Regressions found and corrected

Three earlier complete campaigns failed and are retained separately:

| Candidate | Mean scoring, old / candidate | CPU/query, old / candidate | Gate |
|---|---:|---:|---|
| Generic dimensional dispatcher | 19.820 / 26.535 ms | 34.373 / 40.598 ms | Failed: scoring +33.88%, CPU +18.11% |
| First specialization | 19.802 / 21.784 ms | 33.698 / 36.317 ms | Failed: scoring +10.01%, p95 +71.79% |
| Per-cell scanner, inherited Python compiler flags | 19.813 / 21.918 ms | 34.443 / 36.111 ms | Failed: scoring +10.62% |

[First comparison](release-integration-20261126/superseded/abba-comparison.json),
[second comparison](release-integration-20261126/superseded/abba-specialized-comparison.json)
and [third comparison](release-integration-20261126/superseded/abba-hoisted-comparison.json)
retain both repetitions and the original thresholds. All retained the same
IDs, scores, counters and recall. None was accepted by rounding away a failure.

The initial regression combined an out-of-line format dispatcher per candidate
with loss of constant-width 1024d weight preparation. The final code inlines the
dot products, restores the historical 1024d weight formula and chooses the
TQ1/TQ2/TQ4 scanner once per cell. A remaining ~2 ms came from CPython's inherited
`-fno-strict-overflow` flags, which prevented GCC from vectorizing the FWHT loop.
The package now explicitly uses the same strict-overflow C semantics as the
standalone Make build for the anchor/cascade engines. This does not enable
floating-point reassociation; BM25 compilation flags are unchanged.

Two separate 24-test kernel runs checked the inherited and corrected compiler
profiles. Preparing weights for 1,536 cells measured 6.939 versus 4.669 ms, with
identical weight, heap and dot-product fingerprints. Assembly inspection showed
restored vector FWHT additions/subtractions. A separate Make-built 600-query
diagnostic scored in 19.836 ms on average before the final installed-wheel
campaign. These diagnostics explain the correction; the four installed passes
above supply the performance qualification.

The slower second new-library pass of the second failed campaign is retained:
its mean read time rose from 13.826 to 30.616 ms, and rerank from 3.167 to
6.755 ms, while scoring stayed at 21.782 / 21.785 ms. No concurrent external
disk reader appeared in the sampled host log. Desktop/ClickHouse CPU activity
remained present. These observations locate the elapsed-time variation but do
not establish its cause; no query or pass was discarded.

### Protocol and limits

The opt-in [comparison gate](../../tests/check_release_regression.py) checks
mean scoring and CPU/query (+10% tolerance), and median/p95 latency (+20%).
These are engineering regression tolerances on this fixed workload, not a
universal latency SLA. Non-finite or invalid measurements are rejected.

The [regression runner](../../tests/bench_release_regression.py) uses the audited
600-query validation panel in its historical shuffled order, 1,536 cells,
a 4,000-candidate prefix pool and 400 reranks on the existing
113,520,750-vector 1024d index with 200,000 cells. Every pass had a fresh exclusive
cgroup capped at 1,000,000,000 bytes without swap and search pinned to GB10 CPU17.
O_DIRECT/O_RDONLY was verified on all three payload descriptors. The runner
requested eviction of its own input files before each pass; hardware caches
were not flushed. Input identities remained unchanged. Opening is separate.

No other FissionDB benchmark service ran alongside this campaign. The host
remained a desktop with other applications; sampled activity is retained rather
than claiming a bare, idle operating system. The scope is local vector retrieval
without ingestion, text/metadata predicates or HTTP/RPC latency. This repeated
development panel is not a new held-out relevance evaluation. The result does
not qualify the x86 build, lower-dimensional large corpora or the complete
hybrid/live workload.

## Remaining limits

The mapped live delta remains bounded. Automatic consolidation, unlimited
adaptive mapped ingestion, network replicas/failover and built-in embedding
generation are outside this first release. Manual consolidation rebuilds ANN
partitions; its recall must be measured before switching to the new base.

Dedicated x86 validation and large-corpus dimension/default qualification are
still outstanding. No 1B or 5B result is established by this record. Native IDs
are uint32 with a reserved sentinel, so a single 5B index requires a format
change. The small-fixture Docker result is not a general under-1-GB guarantee
for arbitrary text, metadata, concurrency or ingestion workloads.
