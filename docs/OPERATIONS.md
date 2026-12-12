# Using FissionDB

## Installation

On Debian/Ubuntu, install the native build dependencies:

```sh
sudo apt-get update
sudo apt-get install build-essential liburing-dev libroaring-dev libxxhash-dev \
  libcurl4-openssl-dev python3-venv
make product
python3 -m venv .venv
. .venv/bin/activate
python -m pip install '.[test]' build
```

This builds `fissiondb-engine` and `libfissiondb_anchor.so`, and installs the
`fissiondb` Python package with `fissiondb-build`, `fissiondb-serve` and
`fissiondb-calibrate`. These instructions install the local repository.

### CPU kernel selection

The generic x86-64 build detects usable CPU/OS features at library load. It uses
AVX-512F/BW for int8 routing and 512-bit TQ1 residual scoring when available,
with AVX2 for shorter vectors and a scalar fallback without AVX2. The AVX-512
kernels do not require VNNI. The ARM NEON path is unchanged.
The build does not enable AVX-512 globally, and no index conversion is needed.

```python
from fissiondb import integer_backend
print(integer_backend())  # avx512bw, avx2, neon-dotprod or scalar
```

For an explicit AVX2 comparison or a workload that performs better with narrower
vectors, set `FISSIONDB_DISABLE_AVX512=1` before starting the process. The value
is read once when the native library loads; changing it afterward has no effect.
Unset, empty or `0` enables automatic selection; any other nonempty value disables
AVX-512. The reported backend concerns int8 routing and TQ1 scoring, not every
operation in a query. TQ2/TQ4 integer kernels are unchanged.

Floating-point kernels are selected separately. CPUs with AVX2, FMA and F16C
use vectorized float32 dot products, Hadamard butterflies and grouped half
conversion. AVX2 is the floating-point default even when integer scoring uses
AVX-512. Set `FISSIONDB_ENABLE_AVX512_FLOAT=1` to compare the wider float kernels
on supported CPUs, or `FISSIONDB_DISABLE_X86_FLOAT=1` to restore the previous
x86 floating-point implementation. The latter overrides the float opt-in;
`FISSIONDB_DISABLE_AVX512=1` also prevents wide float selection. All switches
are read at library load. The C diagnostic `anchor_float_backend()` reports
`generic`, `neon`, `avx2-fma` or `avx512`.

Vectorized float reductions may produce small score differences from a scalar
sum. The half conversion saturation policy and normalization order are retained;
no index format migration is required. Compare recall as well as latency.

Instruction width alone does not predict retrieval latency. Compare the same
index, query budget, cache policy, memory cap and CPU affinity on the same host.

## Create an index

For live ingestion from an empty collection:

```sh
fissiondb-build create --index /data/collection --dim 768 \
  --max-cells 300000
fissiondb-serve --collection /data/collection --workers 4
```

`AnchorIndex.create(path, dim=768)` provides the same operation in Python.
The destination must not exist. The native engine creates representatives from
inserted vectors and splits overflowing cells automatically. Supported input
dimensions are 1–1024. By default, the native engine resolves cell capacity as
`max(64, 2 × input_dimension)`: 256 at 128d, 1,024 at 512d, 1,536 at 768d and
2,048 at 1024d. The original dimension is used, not the padded residual width.
`cell_capacity=None` or `0` in Python, or `--cell-capacity 0` in the CLI, selects
this policy; an explicit 64–65,536 overrides it. The cell-count ceiling remains
2–1,000,000. The resolved values persist with the collection, and the create CLI
reports `cell_capacity`. Read it in Python with `index.fission_capacity`.

Reopening a collection retains its saved threshold, including an older default
or a manual override. Automatic sizing runs only when creating a new fission
configuration; it adds no calibration scan or per-insertion decision. The rule
is a starting policy for cell sizes, not a guarantee of recall or constant total
RAM across geometries. It does not change probes, reranks or residual encoding.

`max_cells` bounds representative growth, not total RAM. For example, 300,000
representatives at an input dimension of 1024 require about 307 MB for int8
centers, plus metadata, allocation capacity, query buffers and the live journal's
in-memory bookkeeping. Once the ceiling is reached, ingestion continues into
larger cells. Monitor `/stats` or `index.fission_stats` for cell count, largest
cell, split timings, arena size and memory owned by the adaptive structure.
This memory counter excludes query buffers, journal bookkeeping and page cache.
Split counts persist; timing counters restart when the process reopens.

Fission runs on one native background worker. New writes are acknowledged after
durable commit and remain searchable on the parent while daughters are prepared.
`index.flush_fission()` waits for the queue to drain without holding the reader
lock. The cell capacity is an eventual target: a pending split can temporarily
exceed it. The cell-count ceiling can prevent further splitting altogether.
An overloaded split queue applies backpressure to vector writes, not readers.

### Semantic live ingestion with category and exact timestamps

The native Fission path can be used without BM25. Declare exact ordered fields
when creating an empty index; their immutable types are persisted and reloaded
on reopening. Existing undeclared fields keep the legacy metadata semantics.

```sh
fissiondb-build create --index /data/live-semantic --dim 1024 \
  --ordered-fields '{"published_at":"timestamp"}'
fissiondb-serve --collection /data/live-semantic --workers 2
```

```python
from fissiondb import AnchorIndex

with AnchorIndex.create("./live-semantic", 1024,
        ordered_fields={"published_at": "timestamp"}) as index:
    doc_id = index.insert(embedding, {
        "category": "science", "published_at": "2026-12-05T12:00:00.000001Z"
    }, idempotency_key="source-record-123")
    with index.context(nprobe=1536, rerank=400) as query:
        ids, scores, details = query.search(query_embedding, where={
            "category": "science",
            "published_at": {"gte": "2026-12-05T00:00:00Z",
                             "lt": "2026-12-06T00:00:00Z"},
        })
```

An acknowledged insertion is already searchable; there is no 60-second
publication timer or 100,000-vector overlay limit on this path. Splits continue
in the background. `update(id, vector, metadata)` replaces the vector and all
metadata together; `set_metadata` replaces all metadata without replacing the
vector; `delete` removes the document from search. All persist through recovery.
Insertions allocate native IDs. Updates retain existing IDs but do not support
`expected_revision`, resurrection or update operation receipts. This is the
`AnchorIndex` API, not an automatic conversion of a mapped `Collection` or an
existing immutable cascade.

Declared fields support `timestamp`, `int64` and `float64`, with scalar equality,
IN lists, `eq/gt/gte/lt/lte`, inclusive `range` and `exists: true`. Multiple fields
are intersected before candidate admission. Timestamps require a timezone or an
integer signed UTC microsecond count; neither hours nor fractional seconds are
discarded. Reversed intervals are empty. Missing/null fields do not match.
The same JSON comparisons work through `/search`. Native document browsing
returns declared timestamps as integer UTC microseconds. Original date strings
and timezone spellings are not retained. `add_metadata` refuses ordered fields
because its union semantics could create multiple scalar values; use replacement.

The declaration is saved in `live/ordered-fields.json` before the first write.
Reopening with a different declaration, or without a declaration file when
encoded ordered data remains, is refused. Portable backups include and verify
the declaration. Do not mix writers from older software that ignores it.

Exact scalar filters currently use 17 native prefix tags per present value; a
range compiles to at most 464 keys, independent of corpus size. The existing
256-tag limit applies to the whole document. Live metadata dictionaries and
Roaring bitmaps remain resident. Frozen metadata can instead use the disk format
described below. Neither representation alone establishes a 2 GB budget at 113M
or 1B: apply a cgroup limit to the complete workload, and measure query latency
during ingestion and checkpoints. The synthetic live validation and remaining
scale limits are recorded in
[the Fission live report](validation/fission-ordered-live-20261205.md).
The subsequent [113M live-ingestion qualification](validation/fission-live-113m-20261205.md)
measures 131,072 inserts beside an
existing 113,520,750-vector base, including category/date filters, updates,
deletions and SIGKILL recovery. It stays within a total 2 GB cgroup, reaching
that limit without memory headroom; served p95 during ingestion is 648 ms,
so it does not meet the 400 ms target or establish performance at 1B.

The opt-in [deferred-publication experiment](validation/fission-delayed-publication-113m-20261206.md)
uses a permanent writer and a separate reader on the same host, sharing one
4 GB cgroup. It followed a paced 1,000-vector/s input for 20 minutes and made
1,200,128 additions visible at 940.97 vectors/s including the final publication.
Maximum arrival-to-visibility lag was 375.32 seconds; served p95 was 457.72 ms,
so the 400 ms target remains unmet. This is a bounded local prototype:
full logical-journal replay, a durable external input queue and automatic
reader-service restart still need work. It is not a production replica or a
1B qualification; the ordinary build does not enable this experiment.

The subsequent [113M local reader topology audit](validation/fission-topology113m-20261206.md)
compares six configurations under a total 4 GB cgroup, with 768 requests and
identical IDs/scores across cases. One CPU and one client achieved 3.293 QPS
and 345.720 ms served p95; four CPUs, four local reader banks and four clients
achieved 5.120 QPS and 944.905 ms p95. These readers share immutable files and
cache, without concurrent ingestion or network traffic. They do not establish
distributed-replica, multiple-NVMe or 1B performance.

See [production topology](production-topology.md) for CPU/device capacity bounds,
shard versus replica placement, bounded admission and the measured concurrency
choices. The guide distinguishes available hardware results from unmeasured
layouts and describes the product's actual controls.

The [DEEP1B USB baseline](validation/deep1b-usb-baseline-20261210.md) records
128 search measurements on a real billion-vector, 96-dimensional index. A
separate audit recovered the query results after the terminal check rejected a
first-open journal-header binding change; the original failed report remains
unchanged. Its USB-storage latency is not an NVMe production qualification.

The [native filtering correction](validation/filtering-1b-a2-20261210.md)
deduplicates repeated immutable metadata payloads and exports dense Roaring
containers directly into the experimental exact mask. Its correctness checks
and standard product rebuild pass (417 tests, plus an installed-wheel smoke
test). The mask experiment remains opt-in; its NVMe latency qualification is
separate from these functional checks.

The [DEEP1B NVMe comparison](validation/deep1b-nvme-filtering-20261210.md)
contains 256 validation measurements on one billion 96-dimensional vectors,
with fixed 2048/400 search budgets, one CPU and a 4 GB total cgroup. The
correction preserves IDs, score bits and recall (98.59375%); median/p95 improve
from 1308/2612 ms to 939/1476 ms. The 400 ms target remains unmet. Metadata
posting reads and unions dominate the remaining filter preparation; the report
separates them from vector IO, scoring and the corrected mask export.

The subsequent [posting-cache experiment](validation/deep1b-filter-posting-cache-20261211.md)
preserves exact results but is not retained as a latency improvement: within
the same 4 GB total cap, a 1 GB decoded-posting cache and lazy unions reduce
median latency from 912 to 835 ms while worsening p95 from 1509 to 1617 ms.
The 256-measurement comparison exposes cache churn and continuing metadata
reads; it does not establish the 400 ms target.

The final [ordered-rank filter qualification](validation/deep1b-ordered-rank-final-20261211.md)
uses an immutable bit-sliced metadata sidecar, four filter workers and in-place
bitmap intersections. On the same real DEEP1B index and one NVMe, 128 new
validation measurements on 64 distinct queries reach 315.250 ms median and
436.528 ms p95, with unchanged 98.59375% recall and identical IDs, score bits
and candidates. The total cgroup peak is 2,694,914,048 bytes under a 4 GB cap,
with no OOM or swap. ANN/residual search remains single-threaded at 2048 probes
and 400 rerank candidates. The earlier 912/1509 ms reference used one CPU and
was not interleaved with these measurements; the comparison includes the
change to four filter workers. The 400 ms p95 target remains unmet.

The separate final live check passes 24 search controls across eight mutations,
including vector/metadata replacement, insertion, deletion, idempotent retry
without resurrection, packing and ordinary reopen. These checks do not qualify
concurrent ingestion throughput or crash recovery. The optional Python API and
HTTP/CLI configuration are integrated and tested on a small fixture; the
[serving profile](validation/ordered-rank-serving-20261211.md) selects the
qualified native library and existing sidecar under 4 GB and four CPUs. HTTP
latency and concurrent-client capacity were not measured by this campaign.

The separate [DEEP1B functional CRUD check](validation/deep1b-nvme-crud-20261210.md)
passes 30 controls with 163 inserted IDs, six Fission splits, vector/metadata
updates, repeated deletion, idempotency and ordinary reopen. Its private
overlay shares only immutable read-only base tags with the measured index.
It does not establish sustained billion-vector ingestion throughput or
crash-recovery performance.

The separate [DEEP 1M/10M pilots](validation/deep-pilots-20261206.md) exercise
96-dimensional vectors, category/date predicates and live CRUD on private
overlays. Their held-out recalls miss the 98% target; their latency and observed
cgroup peaks are reported with the preparation-cache accounting limitation.
They are not billion-vector or semantic 1024d results.

### Frozen metadata with a private live overlay

An existing frozen index, including a 113M index, can retain its original vectors
and residual files while using `base-tags.bin` for category/date postings on
disk. The file lives in the new private `live_dir`; it covers the frozen IDs
`[0, base_count)`. New insertions allocate IDs from `base_count` onward. Preparing
this metadata file is an offline operation, separate from vector ingestion and
served query timing. It requires a builder that emits the native `FISBTG01`
format for the exact frozen index and metadata schema; there is no automatic
conversion of arbitrary metadata or a mapped `Collection` at server startup.

Activate it in this order:

1. Select a new, empty private live directory. Open the existing frozen index
   with that directory and declare its ordered fields, then close the handle.
   This creates the native journal header and `ordered-fields.json` without
   inserting vectors or metadata records. An existing frozen vector count is
   allowed at this stage.
2. With the handle closed and no writer running, publish the verified
   `base-tags.bin` into that directory. Its base count and index fingerprint
   must match the new journal, and its encoded fields must use the saved schema.
   The builder must preserve the frozen IDs and validate the metadata coverage
   required by the workload. Keep the original metadata and vector sources
   immutable.
3. Reopen the index using the same `live_dir`. The native loader attaches the
   file automatically and binds its header identity durably to the journal
   before accepting writes. Enable Fission for the new overlay if needed.

For example, the initialization and subsequent open are:

```python
from fissiondb import AnchorIndex

paths = dict(directory="/data/index", base_path="/data/base.f16bin",
             residual_dir="/data/residual", live_dir="/data/new-live")
with AnchorIndex(**paths, ordered_fields={"published_at": "timestamp"},
                 auto_pack_bytes=0):
    pass  # New private overlay only: do not insert or set metadata yet.

# Offline preparation publishes verified /data/new-live/base-tags.bin here.

with AnchorIndex(**paths, fission_cell_capacity=0, auto_pack_bytes=0) as index:
    # Saved types and base metadata reload automatically.
    print(dict(index.ordered_fields))
```

Attachment is refused after the journal already contains records. Declaring
ordered types after installing base metadata is also refused: save the schema
first. Once bound, a missing or differently identified `base-tags.bin` prevents
opening the overlay. Do not edit the journal binding or replace the metadata
file in place. Opening checks the format, base count, index fingerprint, file
layout and checksummed key index; each requested bitmap is checked when read.
The saved ordered-field declaration remains immutable on reopen.

The engine opens base metadata read-only. Its sorted key index stays in RAM;
portable Roaring postings are read on demand, and identical postings can share
one payload. A filter combines base postings with live postings under the query
read lock. `set_metadata(id, ...)` and `update(id, vector, metadata)` hide all
original base tags for that ID before applying the replacement, including an
empty replacement. `add_metadata` keeps its union semantics for undeclared
fields. Deletions hide the ID from both sources. These masks and replacements
are journaled and survive compaction and recovery; the frozen metadata file is
unchanged.

The format currently caps the resident key index at 64 MiB and each serialized
posting at 512 MiB. These are format/allocation guards, not a total-memory
budget: decoding postings, combining filters, live metadata, query buffers and
file cache also consume memory. Highly distinct dates can produce many keys;
sharing identical postings does not remove that key-count cost.

`keys()` and `documents()` are administrative operations. They may scan all
distinct base posting payloads, even for a small document page; `keys()` also
materializes the returned key list in Python. Legacy regex predicates enumerate
keys through this path. Keep these operations out of the measured search loop
and schedule them separately from latency-sensitive traffic. Exact declared
date ranges compile directly to prefix keys and do not enumerate the dictionary.

Live snapshots include an independent copy of the bound `base-tags.bin` and the
ordered-field declaration alongside the committed journal prefix. Portable
backups inventory and SHA-256-check these files; restore requires them when
declared by the manifest. Provision space for their copies as well as the
frozen vectors/index. Existing backups without base metadata remain readable.

### Adjust adaptive cell capacity

For an existing adaptive collection, change the split threshold through the
native API rather than editing its files:

```python
index.set_fission_capacity(1536)
index.flush_fission()  # wait if the next measurement needs a drained topology
print(index.fission_capacity)
```

The change persists atomically, keeps the current representatives until normal
background splits publish replacements, and queues all existing oversized cells.
Increasing the threshold does not merge cells. To preserve bounded split scratch,
a reduction is rejected if an existing cell exceeds the new threshold plus 512
entries while the cell-count ceiling permits more splits. Reduce in stages and
flush between stages in that case. The setting does not change query probes,
rerank count or residual encoding. Adaptive representatives use the native input
width (768 bytes each for 768d), independently of the residual transform's padded
width. Smaller cells create more representatives. Memory also depends on spare
array capacity and metadata: `center_bytes` measures used representative payload,
`center_allocated_bytes` measures its allocation, and `owned_bytes` covers the
adaptive structure. Measure recall and memory before adopting a threshold policy.

Progress counters include `pending_cells`, `preparing`, `queries_during_prepare`,
`delta_records`, `backpressure_waits`, `scratch_bytes` and `peak_scratch_bytes`.
Scratch counters exclude the worker's 1 MiB stack and representative-array growth.
`publish_max_ms` measures the final descriptor swap with the write lock held;
it excludes lock acquisition, chunk reservations, journal commits and maintenance.
End-to-end query latency must still be measured under the intended workload.

To reopen from Python, supply the collection directory, its `base.f16bin`,
`residual` and `live` paths to `AnchorIndex`, as in the examples below. Fission
configuration loads automatically. To add adaptive live ingestion to an existing
residual index, use `fission_cell_capacity=0`, or pass
`--fission-cell-capacity 0` to the server. This selects the native-dimension rule
for a new configuration and retains the threshold if already saved. Omit the
option when simply reopening a collection; its full configuration loads from
disk. Frozen cells remain immutable.

For an offline frozen build:

The input format is a little-endian uint32 row count and dimension, followed by
float16 vectors. Choose the representative count for the corpus and RAM budget;
the following example uses 4,096 and requires at least that many input vectors.

```sh
./fissiondb-engine abuild /data/base.f16bin /data/index 4096 \
  --m 2 --eps 999 --tqbits 1 --seed 52
fissiondb-build convert --index /data/index --base /data/base.f16bin \
  --output /data/residual
```

Residual conversion supports dimensions 1–1024, TQ1/2/4 source codes and one to
four assignments. It is resumable; published residual files are immutable.
Build memory and speed must be sized separately from retrieval memory.

## Serve and query

```sh
fissiondb-serve --index /data/index --base /data/base.f16bin \
  --residual-dir /data/residual --live-dir /data/live \
  --nprobe 1536 --rerank 400 --auto-pack-bytes 1048576
```

The 1,536/400 setting reproduces the documented MS MARCO retrieval budget; it is
not a universal quality guarantee. Adaptive collections default to 1,536 cells
and 400 reranks. Fixed collections default to half the padded dimension, bounded
to the number of cells. Validate recall on
representative queries and exact ground truth, including each intended filter.
`fissiondb-calibrate` provides optional offline calibration from a supplied
workload; ingestion does not need to run that workflow.
The optional query-adaptation policies currently apply to the frozen reader;
adaptive live cells use the requested `nprobe` budget.

HTTP endpoints include `/health`, `/stats`, `/search`, `/insert`, `/insert_batch`,
`/update`, `/delete`, `/metadata`, `/metadata/add`, `/compact` and `/pack`.
Mutations use POST JSON. For a non-loopback bind, set `FISSIONDB_API_KEY` and send
`X-API-Key`; terminate TLS at a reverse proxy. Use stable idempotency keys for
batch ingestion to resolve ambiguous acknowledgements.

Metadata filters run natively before approximate candidate admission and exact
reranking. Supported predicates include equality, membership, conjunction,
inclusive numeric ranges, existence and regex over values. Use one consistent
type per field and configure decimal precision for float fields. Metadata
postings consume RAM and are not a general full-text index.

## Updates, deletion and backups

```python
from fissiondb import AnchorIndex
from fissiondb.backup import create, restore

with AnchorIndex('/data/index', '/data/base.f16bin',
                 residual_dir='/data/residual', live_dir='/data/live') as index:
    doc_id = index.insert(vector, {'category': 'news'})
    index.update(doc_id, replacement_vector, {'category': 'news'})
    index.delete(doc_id)
    index.pack_live()
    create(index, '/backups/snapshot-001')

options = restore('/backups/snapshot-001', '/data/restored')
```

IDs are stable and never reused. Repeating a deletion is safe, and tombstones
survive restart and compaction. Immutable frozen files retain their allocated
space. The compressed live snapshot accelerates reads; current live vectors
remain in the authoritative journal.

For adaptive collections, `/pack` and `index.pack_live()` persist a checkpoint.
Automatic checkpointing defaults to a 256 MiB journal-growth threshold checked
every 30 seconds; `--auto-pack-bytes 0` disables it. Checkpoints allow retired
code chunks to be reused but do not shrink the arena file. Split preparation
overlaps readers; publication briefly holds the live write lock. Checkpointing
and compaction also acquire the worker's maintenance mutex and hold the live
write lock, so requests can still wait for those operations.
Compaction rebuilds adaptive cells and can be expensive on a large live corpus.
Close normally to attempt a final checkpoint; journal recovery also handles
unclean shutdowns. Restore rebuilds derived files from the committed journal.

Size live storage separately: journal and row files both hold padded float32
vectors. A 768-dimensional vector is padded to 1024, using roughly 8 KiB across
those two files before metadata and codes. Large frozen retrieval measurements
do not establish the disk footprint or throughput of a large live collection.

Backups copy all required frozen files, originals and a committed live prefix;
restore verifies their SHA-256 checksums. Provision disk space for an independent
copy. Existing version-one backup manifests remain readable after the rename.

## Memory and Docker

`--memory-bytes` (Python `index.context(memory_bytes=...)`) is a native query
allocation budget. Its accounting includes the index bytes known when the
context is created, that context's buffers and its bounded query workspace.
It neither reserves that amount nor caps the complete process. Each HTTP worker
uses a separate context. Contexts do not share one enforced aggregate budget.
Later live growth, metadata decoding, Python objects, maintenance and page cache
must also fit in RAM.

Enforce a total 2 GB decimal cap with an external cgroup, for example
`MemoryMax=2000000000` and `MemorySwapMax=0`. Put the whole service, including its
ingestion threads and background workers, in that cgroup. A 1,000,000,000-byte
query budget and the service's other allocations all count toward the same
2 GB cap. Size concurrency and query budgets together, then inspect
`memory.peak`, `memory.events` and swap usage, as well as process RSS. Opening,
live ingestion, splits, checkpoints and file cache are part of the total;
a separate offline oracle is preparation rather than served
query latency. Measure tail latency under the intended write and read load.

Docker's default seccomp profile blocks the io_uring calls required by the
engine. Generate an explicit profile from this pinned Moby source:

```sh
curl -fsSL https://raw.githubusercontent.com/moby/profiles/61eaf32614c7c71b60bd8927d3e6a4ffc8ff1f31/seccomp/default.json -o docker-default.json
python scripts/allow_uring_seccomp.py docker-default.json fissiondb-seccomp.json
docker build -t fissiondb:dev .
docker run --rm --security-opt seccomp="$(pwd)/fissiondb-seccomp.json" \
  --memory 1g --memory-swap 1g -p 127.0.0.1:8080:8080 \
  --mount type=bind,src=/absolute/data,dst=/data \
  -e FISSIONDB_API_KEY fissiondb:dev --host 0.0.0.0 \
  --index /data/index --base /data/base.f16bin \
  --residual-dir /data/residual --live-dir /data/live
```

The generator only adds `io_uring_setup`, `io_uring_enter` and
`io_uring_register` to the supplied profile. The host kernel must support them.
Export the API key in the launching shell first. Docker's `1g` is one GiB;
published measurements use the explicit decimal-byte cap shown in their report.

## Validation

For bulk loading, set `FISSIONDB_INGEST_THREADS` before opening the collection
(default 1, valid range 1–256). It parallelizes routing and residual encoding
within insertion batches; journal commits and the split worker remain serialized.
For example, `FISSIONDB_INGEST_THREADS=20 OMP_WAIT_POLICY=PASSIVE python ingest.py`
uses up to 20 ingestion threads. The process must have affinity to the intended
CPUs. This does not increase the number of search threads. Measure actual CPU use
and throughput: IO, fsync and split backpressure can limit scaling.

```sh
make test
python -m build
```

The test suite exercises query correctness, residuals, dimensions, filters, live
mutations, automatic fission, concurrent readers, deletion, journal recovery,
cache corruption, packing, compaction and backup/restore.
Concurrency tests pause a worker with unpublished daughters and require reads,
writes and deletions to remain visible; they also exercise crashes and worker
failure while a writer is waiting for backpressure to clear.
Small-corpus correctness tests do not establish large-corpus recall or throughput.

Adaptive IO tests compare IDs and scores across unit/grouped reads, overlap on
and off, and buffered/direct reads. They also corrupt a code while another
batch is in flight and check that all IO drains before the context closes.
Append concurrency tests pause before writing and after durability but before
publication: searches must complete against the old state, then include the
new records after acknowledgment. Crash/failure tests verify journal recovery.

### Rebuild-based performance regression gate

Run `tests/bench_live_regression.py` on both revisions using the same host,
CPU pair, memory cgroup and input files. Each run refuses an existing output
directory and builds a fresh adaptive index. The last quarter is ingested with
a concurrent reader; a quiescent pass then measures recall against exact GT for
the complete selected prefix. Concurrent prefix queries are not compared to
full-corpus GT. For example, with externally supplied real embeddings:

```sh
PYTHONPATH=scripts python tests/bench_live_regression.py \
  --source /data/base.f16bin --queries /data/queries.npy \
  --truth /data/gt-1000000.npz --rows 1000000 \
  --ingest-cpu 0 --search-cpu 1 --output /results/baseline
# Switch/build the candidate revision, then use a different output directory:
PYTHONPATH=scripts python tests/bench_live_regression.py \
  --source /data/base.f16bin --queries /data/queries.npy \
  --truth /data/gt-1000000.npz --rows 1000000 \
  --ingest-cpu 0 --search-cpu 1 --output /results/candidate \
  --baseline /results/baseline/report.json --require-contiguous --require-direct
```

The default gate fails if mean recall@10 drops by more than 0.005, median latency
increases by more than 10%, or p95 increases by more than 20%, in either the
quiescent or concurrent pass. Thresholds are explicit command-line options.
Use an external cgroup (for example `MemoryMax=2000000000`, `MemorySwapMax=0`)
and avoid other disk-intensive work when establishing performance baselines.
There is no forced cache eviction in this gate. Different rebuilds may produce
slightly different split topologies; the correctness suite separately requires
identical query results across IO schedules on the same index.

The GitHub Actions workflow **Rebuilt live performance comparison** runs on
engine pull requests and can also be dispatched manually with a baseline ref. It
rebuilds both revisions on a seeded 65,536-vector fixture with independent
queries and exhaustive FP64 GT. It enforces the same 2 GB cgroup for both runs.
Its 25% median / 50% p95 tolerance accounts for shared-runner noise; dedicated
real-corpus measurements should use the stricter defaults above. Regular CI
runs the deterministic IO scheduling and publication correctness checks.

The candidate CI run additionally requires exactly one code read per selected
nonempty cell in the quiescent pass, and verifies that all live code reads use
direct IO in both passes. These gates fail independently of recall or timing
noise, including if direct IO silently falls back to buffered reads. The default
IO policy is also checked at dimensions 128, 768 and 1024. Direct IO is the live
code default; `query.residual_io(direct=False)` remains available for workloads
that benefit from a resident page cache. Layout tests cross 512/1024/2048-entry boundaries, exercise fission and
cell-count ceilings, and verify the invariant again after checkpoint/reopen.
Legacy migration tests compare every encoded byte and representative and kill
the opener before arena replacement, after replacement and after checkpoint
publication. A separate recovery test retains an uncheckpointed journal tail.

For adaptive queries, `stats['live']` reports the direct lock-wait timer, routing,
IO submit/wait, code scoring and reranking, plus read/submission/overlap counts.
IO time includes rerank waits and overlaps scoring, so these timers are not an
additive wall-time breakdown. The legacy `rerank_ms` field still aggregates the
adaptive live path; use `stats['live']` to diagnose it.
