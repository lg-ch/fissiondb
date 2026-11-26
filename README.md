<p align="center">
  <img src="fissiondb-logo.png" alt="FissionDB logo: progressive cell division" width="180">
</p>

# FissionDB

Vector retrieval for large collections with a small RAM footprint. FissionDB
keeps compact cell representatives in memory, streams compressed residuals
from local SSD storage and reranks selected candidates against original vectors.

The current development build packages the C engines, Python `Collection` API,
typed metadata, BM25/hybrid retrieval and a local web console together. This is
**release preparation, not a qualified stable release**. The large-index
measurements below describe their recorded formats and hardware; they are not
new measurements of every feature in the combined package.

## Current architecture

For an immutable cascade base:

1. Score native-width int8 representatives and choose cells to explore.
2. Read compact residual prefixes from contiguous SSD regions using O_DIRECT
   and overlapping IO; filter before candidate admission.
3. Refine retained candidates using their remaining residual bits.
4. Read original float16 vectors and compute exact cosine scores.

The mapped `Collection` coordinates text, exact metadata, replacement vectors
and deletion masks through a durable SQLite journal. Publication makes a whole
hybrid generation visible atomically. New and replaced vectors are scored from
a **bounded live overlay**; the immutable cascade remains unchanged. A newly
created mapped collection starts with an empty base and fills this overlay.
It does not yet automatically turn ongoing ingestion into newly split cascade
cells. Its default 100,000 live-vector limit is a capacity limit, not a suggested
maximum total corpus size for an already populated immutable base.
Manual offline consolidation rebuilds the published documents into a new
immutable base and releases overlay capacity, preserving IDs, revisions and
operation receipts. It creates an independent destination; the source remains
unchanged. New partitions require recall validation before switching indexes.

Representatives occupy the input dimension in RAM. Dimensions 1–1024 select
TQ4/TQ2/TQ1 encoding and a power-of-two residual transform, with up to 512 stored
residual bits; a 768d representative remains 768 bytes even when its transform
uses 1024 coordinates. Search budgets are explicit and dimension-based defaults
are starting points, not recall guarantees. The new dimensional cascade has
small-fixture correctness coverage; large-corpus recall across these dimensions
still needs qualification.

Queries share immutable routing and metadata structures. Each concurrent
session owns IO buffers and scratch. ARM NEON and runtime-selected x86 AVX2 /
AVX-512 kernels already exist; the newly integrated path still requires its
own dedicated x86 performance validation. Searches never compile native code.

Local index-pattern searches use common BM25 corpus statistics before lexical
candidate pruning, merge exact cosine scores for the dense branch and apply
one RRF to the two combined rank windows for hybrid retrieval. Results retain
their index and document IDs. Each index snapshot stays fixed during the query;
this is not a distributed transaction or a network replication protocol.

The older `AnchorIndex` API retains adaptive live-cell fission and its existing
formats. Its ingestion/storage behavior differs from mapped `Collection`.
[Mapped collection guide](docs/Collections.md),
[legacy engine operations](docs/OPERATIONS.md) and
[architecture](docs/ARCHITECTURE.md) describe those boundaries.

## Build and run

The current target is Linux with Python 3.10+, x86-64 or ARM64 supporting
ARMv8.2-A with dot-product and FP16 instructions, and local SSD storage. The
ARM build requires those extensions; it does not dispatch to older ARM CPUs.
Building from source needs GCC, OpenMP, liburing,
CRoaring, xxHash, libcurl and SQLite development headers. On Debian/Ubuntu:

```sh
sudo apt-get install gcc make python3-venv liburing-dev libroaring-dev \
  libxxhash-dev libcurl4-openssl-dev libsqlite3-dev
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
```

The package build includes the anchor engine, cascade variants, native BM25
scorer and browser assets. `make product` is the alternative developer build
for running tests from the source checkout. An installed wheel uses precompiled
libraries; it does not import an `experiments/` directory at runtime.

This small runnable example uses artificial 3d vectors to demonstrate the API,
not an embedding model or relevance benchmark:

```python
from fissiondb import Collection, IndexMapping

mapping = IndexMapping(3, "demo-unit-vectors", {
    "body": "text", "category": "keyword", "published_at": "timestamp",
})
with Collection.create("./demo-index", mapping, start_worker=False) as index:
    receipt = index.upsert(
        1, [1.0, 0.0, 0.0],
        {"body": "Battery recycling", "category": "science",
         "published_at": "2026-01-01T00:00:00Z"},
        operation_id="demo-import-1",
    )
    index.publish()
    ids, scores, details = index.search(
        [1.0, 0.0, 0.0], "battery", mode="hybrid",
        where={"category": "science"}, top_k=10,
    )
    print(ids, scores)
```

After the handle closes, open the console on the containing directory:

```sh
fissiondb-console --root "$(pwd)" --discover --port 8090
```

Visit <http://127.0.0.1:8090>, load `demo-index`, and inspect or search it.
The sidebar includes **Mappings**, a persistent **Console DSL**, and **Discover**
with document tables, clickable filters and WHERE expressions over index patterns.

Only one process owns a mapped collection at a time. The console supports typed
creation, document mutations, index-name patterns, resource totals and an
explicit preview/confirmation flow for physical index deletion.

A parameterized search can be entered in the playground:

```sql
FROM "demo-*"
SEARCH HYBRID(text=:question, vector=:embedding)
WHERE category = "science"
LIMIT 10
```

Provide `question` and `embedding` separately. Embeddings must come from the
same model as the collection; FissionDB does not generate them automatically.
The first language supports AND, equality, IN, exact numeric/date comparisons
and EXISTS. [Mappings and language](docs/MAPPINGS_QUERY.md) describe its limits.
[The console guide](docs/console.md) describes HTTP routes and index patterns.

[Collection creation, import, publication, consolidation and backup](docs/Collections.md)
provide the complete local lifecycle. `fissiondb-serve` remains the legacy
anchor HTTP service; mapped collections use the integrated console/API process.

## Measured retrieval performance

The integrated ARM engine was rechecked on the existing 113M index. The first
row below measures its installed wheel; the older reader is retained separately
for historical context. Neither is a latency promise for arbitrary hardware or
a benchmark of concurrent ingestion, metadata and BM25 together.

| Path and corpus | Vectors | Dimensions | Recall@10 | Median | p95 | Measured memory peak |
|---|---:|---:|---:|---:|---:|---:|
| Integrated cascade, MS MARCO v2 | 113,520,750 | 1024 | **95.92%** | **44.25 ms** | **49.50 ms** | **515.82 MB RSS / 731.37 MB total cgroup** |
| Historical frozen residual reader, MS MARCO v2 | 113,520,750 | 1024 | 96.25% | 52.69 ms | 62.59 ms | 261.74 MB reported RAM |

The integrated comparison used one GB10 CPU core, O_DIRECT on local NVMe,
200,000 representatives, 1,536 cells, a 4,000-candidate prefix pool and 400 exact
reranks, under a 1 GB cgroup without swap. Two 600-query passes per engine
preserved all IDs, scores and IO/candidate counts against the previous cascade.
The previous cascade measured 44.13 ms median; the installed package measured
44.25 ms. Opening took 0.425–0.426 seconds and is excluded from query latency;
memory peaks include opening and the cgroup total includes charged file cache.
[Installed-build qualification and retained regression evidence](docs/validation/release-integration-20261126.md).

The frozen run used one GB10 CPU core, 200,000 representatives, 1,536 cells and
400 reranks. Original vectors were on local NVMe. Its 600 query-to-document
queries used requested page-cache eviction before each query under a 1 GB
cgroup without swap. Hardware caches were not flushed. Timings exclude HTTP,
network and concurrent ingestion; the panel was reused during development.
[Protocol, evidence and scope](docs/BENCHMARKS.md).

On the same 113M index, a Kamatera x86 VM measured **112–113 ms median with
AVX-512BW**, versus **122–128 ms with AVX2**, preserving results and recall.
[Controlled comparison](docs/validation/avx512-20260930.md) records the guest
hardware and variability; it is not a dedicated-x86 result for the new package.

A separately rebuilt **10M-vector, 768d adaptive live index** measured
**77.20 ms median / 95.38 ms p95, 97.15% recall@10**, one GB10 core and a 2 GB
cgroup. [Contiguous/direct-IO protocol](docs/validation/contiguous-direct-20260927.md).
Appending **50,000 vectors** with three cores for ingestion, fission and search
measured **77.94 / 83.00 ms**, **881 vectors/s acknowledged** or **609 vectors/s
including split drainage**. Lowering cell capacity on the resulting 10.05M
collection reduced candidates by 29%, with fixed-budget recall changing from
97.17% to 96.52%. These measure `AnchorIndex` live fission, not the mapped delta.
[Live protocol](docs/validation/live50k-native-centers-20260927.md).

The immutable cascade's shared sessions measured **40.25 QPS, 98.42 ms median /
116.71 ms p95**, with **95.92% recall@10** on MS MARCO 113.5M, using four
vector-only sessions on two GB10 cores. Total cgroup peak, including opening
and cache, was **741 MB**. [Concurrency protocol](docs/validation/qps-distributed-20261123.md)
records repeats, IO variability and the separately measured hybrid workload.

On an aligned **1M-passage hybrid fixture**, grouped lexical postings gave
**222 ms median / 286 ms p95**, **97.66% mean agreement** against an exact
bounded RRF reference, and **673 MB peak total memory**, one GB10 core.
[Hybrid protocol](docs/validation/bm25-hybrid-1m-20261122.md) distinguishes exact
BM25, vector recall and hybrid agreement; these are not judged RAG relevance.
A separate **6,000-operation live test** under 1 GB measured a maximum observed
acknowledgement-to-publication delay of **60.33 seconds**.
[Mutation protocol](docs/validation/live-hybrid-1m-20261123.md). It validates that
finite workload, not unlimited ingestion or a universal freshness SLA.

## Scope and remaining release work

- The mapped API supports scalar keyword/boolean metadata and exact int64,
  float64 and zoned timestamps, with BM25 and hybrid search. Multi-valued base
  metadata is not yet supported by `Collection`; regex is not in its query language.
- Live publication defaults to 60 seconds, configurable from 60 to 300. The
  interval is a scheduling target. Queue/delta limits and errors are visible;
  accepted and published sequences are distinct.
- The overlay is bounded. Manual offline `compact` renews its capacity in an
  independent collection. Automatic consolidation is not implemented. Deletion
  hides data after publication and does not erase the source immutable files.
- Offline snapshots preserve the entire collection, pending journal and exact
  types, and restore verified file bindings at a new location. Close the owning
  process first. Storage for an independent copy is required.
- Local index patterns support vector, BM25 and hybrid search with compatible
  mappings. The coordinator supplies common BM25 statistics before pruning and
  performs one hybrid RRF after combining the dense and lexical branches.
  Network replication and failover are outside this first release.
- Native allocation counters are not total process/cgroup memory. RAM and
  latency must be measured with the intended concurrency, filters and ingestion.
- Native document IDs are uint32 with a reserved sentinel. There is no measured
  1–5B result yet; a single 5B collection requires an identity/format change.

See the [release checklist](docs/release-roadmap.md). The ARM development artifacts
and retained 113M vector path are locally qualified; dedicated x86 and broader
large-corpus qualification remain open.

## License

Apache-2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
