# Mapped collections

`Collection` is the local public API that binds the dimensional residual
cascade, BM25, typed metadata and durable live mutations. The Python package
contains the native libraries and console assets; opening/searching does not
compile code or load an experiment directory. This guide describes the current
development build, not a completed stable-release qualification.
It targets Linux x86-64 and ARM64 with ARMv8.2-A dot-product and FP16 support;
the ARM binaries do not provide a fallback for CPUs lacking those extensions.

## Create and open

A mapping fixes the embedding dimension, model identifier, cosine metric and
field types. Unknown fields and incompatible values are rejected. See
[mapping semantics](MAPPINGS_QUERY.md) for exact int64/date/null behavior.
The mapped cascade currently requires scalar metadata, even though the mapping
validator can describe multi-valued keywords for other adapters.

Save this small demonstration as `mapping.json`:

```json
{
  "version": 1,
  "vector": {"dimensions": 3, "model": "demo-unit-vectors", "metric": "cosine"},
  "fields": {
    "body": {"type": "text", "required": true},
    "category": "keyword",
    "published_at": "timestamp",
    "revision": "int64",
    "enabled": "boolean"
  }
}
```

```sh
fissiondb-build create --index ./collections/articles-2026 --mapping mapping.json
fissiondb-console --root ./collections --discover --port 8090
```

The destination must not exist. A real collection should declare its actual
embedding model and dimension. Supplying a vector does not generate or verify
its model provenance automatically.

The console inventories collections without loading the native index. Load an
index before querying it. A mapped collection has one process owner; unload it
in the console before opening it separately in Python or running offline CLI
maintenance. To reopen in Python:

```python
from fissiondb import Collection

with Collection("./collections/articles-2026", query_sessions=2) as index:
    print(index.count, index.stats())
```

`query_sessions` controls independent query contexts sharing immutable routing
and column directories. It can change on reopen. Each native session owns
approximately 16 MiB of IO buffers plus scratch, in addition to the shared
allocations and SQLite caches. Runtime options include `cache_bytes`, `probes`,
`pool` and `rerank`; defaults are 32 MiB of SQLite cache budget, a dimension-based
probe budget, a prefix candidate pool of 4,000 and 400 exact reranks.
These budgets are not a process memory cap; use a cgroup for a total limit.

## Mapped console in Docker

The image's default entry point, `fissiondb-serve`, runs the legacy anchor
service. Override it with `fissiondb-console` for mapped collections. From the
repository root, first build `fissiondb:dev` and generate
`fissiondb-seccomp.json` using the pinned profile and helper in
[Memory and Docker](OPERATIONS.md#memory-and-docker). That profile allows the
three required io_uring calls; the host kernel must also support them.

Export `FISSIONDB_API_KEY` in the launching shell, then use a new empty host
directory for this example:

```sh
: "${FISSIONDB_API_KEY:?Set a console API key before starting the container}"
fission_console_data="$(mktemp -d "$(pwd)/fissiondb-console-data.XXXXXX")"
mkdir "$fission_console_data/collections"
docker run --rm --user "$(id -u):$(id -g)" \
  --security-opt seccomp="$(pwd)/fissiondb-seccomp.json" \
  --memory 1g --memory-swap 1g -p 127.0.0.1:8090:8090 \
  --mount "type=bind,src=$fission_console_data,dst=/data" \
  -e FISSIONDB_API_KEY --entrypoint fissiondb-console fissiondb:dev \
  --host 0.0.0.0 --port 8090 --root /data/collections \
  --state /data/console.json --discover
```

Open <http://127.0.0.1:8090> and enter that key when prompted. The process binds
inside the container to `0.0.0.0`, which requires the API key; Docker publishes
the port only on the host's loopback address. HTTP clients send the key in
`X-API-Key`; there is no `--api-key` option. Create a mapped collection in the
console under `/data/collections`. Its files and the catalog persist in
`$fission_console_data` after the container exits. The example uses the host
user's UID/GID for those files. Docker's `1g` is one GiB, not one decimal GB;
it is a runtime cap, not a guarantee that every index/workload fits.

The ARM image passed a small native API/HTTP smoke with the explicit io_uring
profile, a 1,000,000,000-byte cap, no swap and no external networking. The HTTP
test used container loopback; it does not measure host port forwarding or
large-index performance. See the
[integration record](validation/release-integration-20261126.md) for artifact
identities and corrected build failures. x86 container qualification remains
outstanding.

## Ingest, replace and delete

```python
from fissiondb import Collection

with Collection("./collections/articles-2026", start_worker=False) as index:
    receipt = index.upsert(
        10, [1.0, 0.0, 0.0],
        {"body": "Battery recycling", "category": "science",
         "published_at": "2026-01-01T00:00:00Z", "revision": 1, "enabled": True},
        operation_id="batch-1-document-10",
    )
    print(receipt.sequence, receipt.visible)
    index.publish()
    replacement = index.upsert(
        10, [0.0, 1.0, 0.0],
        {"body": "Updated battery recycling", "category": "science",
         "published_at": "2026-01-02T00:00:00Z", "revision": 2, "enabled": True},
        operation_id="batch-2-document-10", expected_revision=receipt.revision,
    )
    index.publish()
    index.delete(10, operation_id="delete-document-10",
                 expected_revision=replacement.revision)
    index.publish()
```

IDs are integers from 0 through `2**32-2`; the all-ones uint32 value is reserved.
Upsert replaces the entire document, metadata and vector. Omitted fields do not
retain old values. A later explicit upsert can resurrect a deleted ID.

An operation ID is required. Repeating it with the same canonical payload
returns the original operation's sequence/revision without replaying an older
value; a different payload raises `LiveConflict`. `expected_revision` provides
an optional optimistic-concurrency check against the latest **accepted** revision.
The document field named `revision` in the example is ordinary user metadata;
it is separate from the receipt's mutation revision.

Acknowledgement means the durable queue has accepted a mutation. Visibility
changes only at publication, atomically across text, metadata, vectors and base
exclusions. Readers already in a snapshot may complete against its old state.
The default worker publishes when a batch is full or the oldest pending request
reaches 60 seconds. `refresh_interval` at creation can be 60–300 seconds. This is
a scheduling target, not a guarantee under overload or storage failure.

`start_worker=False` provides explicit publication. Each `publish()` commits one
bounded batch; call it until `index.live.stats()['pending']` is zero to drain a
larger backlog. Closing does not implicitly publish queued work; reopening can
resume it. `index.live.wait_visible(sequence, timeout)` can wait for a particular
accepted sequence. Publication failures are surfaced and must be investigated.

## JSONL import

Unload/close the collection first. Each line contains `id`, `vector`,
`document` and a stable `operation_id`; `expected_revision` is optional:

```json
{"id":10,"vector":[1.0,0.0,0.0],"document":{"body":"Battery recycling","category":"science","published_at":"2026-01-01T00:00:00Z","revision":1,"enabled":true},"operation_id":"import-10-v1"}
```

```sh
fissiondb-build import --index ./collections/articles-2026 --input documents.jsonl
```

Import streams lines and publishes bounded batches. It is not an all-or-nothing
transaction for the whole file. On failure it reports how many lines were
accepted during that invocation and the current queue state. Reuse stable
operation IDs when retrying after an ambiguous interruption; do not generate
new IDs for every retry.

## Search and inspect

```python
with Collection("./collections/articles-2026") as index:
    vector_ids, cosine_scores, vector_stats = index.search(
        [1.0, 0.0, 0.0], where={"category": "science"}, top_k=10,
    )
    text_ids, bm25_scores, text_stats = index.search(
        text="battery", mode="text", where={"enabled": True}, top_k=10,
    )
    hybrid_ids, rrf_scores, hybrid_stats = index.search(
        [1.0, 0.0, 0.0], "battery", mode="hybrid",
        where={"published_at": {"gte": "2026-01-01T00:00:00Z"}},
        top_k=10, rank_window=100, lexical_window=100,
    )
    print(index.documents(start_id=0, limit=50))
```

Vector search uses exact cosine scores for the final candidates. Text search
uses BM25. Hybrid retrieval fuses the independently filtered lexical and dense
windows with RRF; its returned scores are RRF scores. Filtering occurs before
candidate admission/ranking. The vector branch merges immutable-base results
with exact scoring of eligible live-overlay vectors, excluding stale versions.

Text/HYBRID search needs at least one mapped text field. The system does not
embed search text implicitly: supply a vector from the collection's model for
VECTOR/HYBRID. Exact ordered fields support signed int64, finite float64 and
zoned timestamps. Regex, arbitrary SQL and boolean query trees are not part of
this first mapped API.

`documents` provides at most 200 rows, filtered by the same mapping, with a
`next_id` cursor. Pagination is live, not a snapshot spanning multiple calls.
It returns the stored combined text body and canonical typed metadata; it is
not a reconstruction of the original JSON. Multiple text fields are combined
in sorted name order, dates become UTC microseconds and optional nulls are
absent. `get_vector(id)` returns the current float16-backed vector as float32,
and rejects unknown/deleted IDs.

The console accepts the same operations through its mapped collection routes.
Its playground also supports the parameterized query language:

```sql
FROM "articles-*"
SEARCH HYBRID(text=:question, vector=:embedding)
WHERE category = "science" AND revision >= 1
LIMIT 10
```

Index patterns resolve to 1–64 loaded collections. Vector search merges exact
reranked cosine scores. Text search computes common document counts, token
counts and query-term document frequencies across the selected indexes before
local BM25 pruning. Hybrid search first combines each branch's scores across
indexes, retains the global rank windows, then applies one RRF. Every hit keeps
its index name and document ID; identical numeric IDs in different indexes
remain different documents.

The console uses this coordinator for mapped index patterns. The Python entry
point accepts already opened collections and a compiled query:

```python
from fissiondb import compile_query, search_collections

request = compile_query(
    'FROM "articles-*" SEARCH HYBRID(text=:q, vector=:v) LIMIT 10',
    parameters={"q": "battery", "v": [1.0, 0.0, 0.0]},
)
# opened_collections maps names to existing Collection handles.
result = search_collections(opened_collections, request,
                            rank_window=100, lexical_window=100)
print(result["hits"])
```

Mappings must be compatible; vector/hybrid searches require the same embedding
model, dimension and metric. Text/hybrid searches require current native BM25
projections with compatible tokenization/arithmetic and supported literal
terms. Unsupported queries fail explicitly. Dense windows cannot exceed any
selected collection's rerank budget. The coordinator fixes a snapshot per
index for the request and visits indexes sequentially; it does not provide a
single atomic generation across independently published indexes. Callers must
bound concurrent requests. The console has bounded admission. See
[console](console.md) and [query language](MAPPINGS_QUERY.md).

## Capacity and preparation

The current mapped collection uses an immutable base plus a bounded live delta.
A new empty mapped collection initially stores all inserted vectors in that
delta. It does not yet automatically create newly split cascade cells while
continuously ingesting.

Default limits are 4,096 pending operations, 256 operations per publication,
100,000 live delta vectors and 4,194,304 shadowed base assignments. Creation can
lower the delta/shadow limits. They persist and must match on reopen. Exhaustion
raises `LiveBackpressure` before accepting a mutation. Publishing pending work
does not reclaim permanently shadowed base assignments. Exact delta scoring
cost grows with the number of eligible overlay vectors.

Manual offline consolidation renews delta/shadow capacity by building a new
immutable base. Reopening or waiting does not bypass these limits. Monitor
`stats()['live']`: accepted/visible sequences, pending operations/age, delta
occupancy, shadows and publication errors. Automatic consolidation remains
future work.

Base preparation builds the durable document-to-assignment map. `create`
performs it once. If creation was interrupted after writing a complete manifest
but before preparation completed, explicitly resume:

```sh
fissiondb-build prepare --index ./collections/articles-2026
```

The Python equivalent is `index.prepare()`, which is idempotent. This operation
validates existing files and builds the mapping; opening an index does not
silently rebuild its vector cells. An incomplete native file conversion still
requires diagnosis; `prepare` cannot repair arbitrary truncated files.

## Manual offline consolidation

Publish all accepted work, then close/unload the source collection. Unlike a
snapshot, consolidation refuses a pending queue. Choose a new independent
destination with capacity for the rebuilt index and temporary packed vectors:

```sh
fissiondb-build compact --source ./collections/articles-2026 \
  --output ./collections/articles-compacted --threads 4
```

The Python equivalent is
`fissiondb.collection_compact.compact(source, output, threads=4)`.
`--anchors` can explicitly set the number of representatives. The thread
setting controls native assignment construction; residual conversion is single
threaded. Construction memory depends on the chosen representative count;
this workflow has no whole-build 1 GiB guarantee.

Consolidation preserves active document IDs, exact stored float16 vectors,
text/typed metadata, revisions, operation receipts and accepted/visible
sequences. It rebuilds representatives, residuals and columns, clears the live
delta and old shadow counts, and preserves deletion and retry semantics.
Only active documents participate in the rebuilt cells. Original ID offsets
remain in the vector file: IDs are never silently renumbered. Address spaces
over 4,096 rows must have at least 25% active rows by default, otherwise the
operation rejects the sparse layout. Category dictionaries are limited to
100,000 values per field and 32 MiB of encoded mappings in total.

The source remains unchanged. The destination manifest is written last; a
failure can leave an incomplete output for diagnosis. The output uses live
coordinator format 2, which older readers reject. Inspect the resulting
`compaction.json`, reopen the destination and measure recall before switching
your application or console registration: the new ANN partitions can change
recall at a fixed probe budget. This operation does not automatically replace
or remove the old collection.

## Offline backup and restoration

Close the collection, including any console owner, before snapshotting it:

```sh
fissiondb-build snapshot --source ./collections/articles-2026 --output ./snapshots/articles-001
fissiondb-build restore --source ./snapshots/articles-001 --output ./collections/articles-restored
```

Both output directories must be new and outside the source directory. The
snapshot covers the mapping, manifest, immutable codes/original vectors,
metadata columns, text and durable published/pending live state. SQLite backup
captures committed WAL frames rather than copying only `text.db`. Checksums
are verified before the restored files are rebound to their new local
identities. The restored collection is opened for validation before success is
returned. Source data is not changed; a read-only SQLite reader may update
transient WAL read marks in its `-shm` file.

The Python functions are `fissiondb.collection_backup.create(source, output)`
and `restore(snapshot, output)`. Snapshot/restore never overwrite an existing
destination. Provision an independent copy's disk capacity. A failed copy may
leave an incomplete output for diagnosis; do not treat it as a valid snapshot.
After successful restoration, inspect the pending queue before expecting new
mutations to be visible. The restore preserves their accepted state; it does
not implicitly publish them.

## Validation scope

Small native tests cover creation, exact typed metadata, vector/text/hybrid
search, concurrent sessions, CRUD, idempotence, restart, capacity limits and
snapshot restoration and manual consolidation. Tests cover consolidation after
updates/deletions, renewed mutation capacity, repeated consolidation, preserved
IDs/revisions/receipts, sparse-ID rejection and restore after consolidation.
Snapshot tests include a nonempty frozen base with metadata columns and live
exclusions. Multi-index tests compare common-statistics BM25 with a single
union index and check global RRF, concurrent queries and snapshot stability
during publication. These tests establish local correctness, not throughput or
recall on a billion-vector corpus. The ARM source-built wheel and container
passed installed API/HTTP smoke tests. The retained 113M regression passed with
95.9167% recall@10, 44.245 ms median and 49.501 ms p95; see the
[qualification record](validation/release-integration-20261126.md) for its fixed
workload, memory and artifact provenance. There is no dedicated x86 measurement
of this integrated build yet.
Historical measurements retain their own format, hardware and workload
contracts.
