# FissionDB local console

The console is a buildless local UI backed by the C engine. It provides a
persistent collection catalog, background load/unload/create/maintenance jobs,
file sizes, native allocation counters, cell distributions and vector search.
There are no frontend packages or external assets to install.

## Run

From a source checkout:

```bash
make -j2 product
PYTHONPATH=scripts python3 -m fissiondb.console \
  --root /data/collections --discover --port 8090
```

From an installed package:

```bash
fissiondb-console --root /data/collections --discover --port 8090
```

Open <http://127.0.0.1:8090>. Repeat `--root` for additional allowed directories.
`--state /path/catalog.json` chooses the catalog file. `--load /path/collection`
loads a collection in the background at startup. The console otherwise inventories
collections without opening the native journal or populating their routing RAM.

## Controls

* Create an empty Fission live index or mapped Collection in 1..1024 dimensions,
  with an explicit engine choice and typed metadata.
* Register or discover existing current-format collection directories.
* Load and unload the native engine, with background job states and errors.
* Rename a catalog label; this does not rename its files.
* Insert, replace or delete mapped documents and publish accepted mutations.
* Inspect legacy anchor histograms and paginated cell details when available.
* Insert 1..256 vectors, replace an existing vector and its metadata, delete an
  ID, flush fissions or pack a Fission live anchor overlay.
* Remove an unloaded collection from the catalog while retaining its files.
* Search mapped collections with vectors, BM25 or hybrid queries and typed
  filters. Probe and rerank controls apply to the legacy anchor runtime.

Mapped collections use `collection.json`, an immutable cascade and a bounded
live reserve. Publication makes mutations searchable; it does not split cascade
cells automatically. Renewing reserve capacity requires manual offline
consolidation with `fissiondb-build compact`. The Cellules tab is only shown when
the runtime supplies a cell distribution.

Legacy anchor indexes use `meta.txt`, `anchors.bin`, `base.f16bin`, `live/`
and `residual/`, and retain adaptive cell fission. An index can only have one open
writer handle; do not load it simultaneously in this console and another engine
process. The `fissiondb-serve` entry point serves legacy anchor indexes.
Directory inspection remains possible while a collection is unloaded. The
console is an administration process, not a new production ingestion scheduler.

There is no text encoder in the console. A pasted vector must come from the
same embedding model as the indexed vectors. Document-ID search uses the current
stored vector, including vector updates, and rejects deleted IDs. That document
can itself be the first result. The optional `where` JSON uses typed mapped
filters or legacy tags according to the collection runtime.
Returned IDs/scores are real engine results; document text is not
invented when the collection stores only embeddings.

## What the measurements mean

**RAM tracked per index** is partial native allocation accounting, separate from
process RSS. Mapped collections include shared native state and search buffers;
SQLite caches, Python objects and allocator overhead remain additional. Legacy
anchor accounting combines frozen-index and live-fission allocations, excluding
metadata and request contexts. Used and allocated int8-center bytes are shown
for legacy anchors. An unloaded index displays an
em dash, not a claim that a loaded index needs zero memory.

**RSS** is read from `/proc/self/status` for the whole console process. It includes
all loaded indexes, Python and active requests. It cannot be attributed exactly
to individual indexes and does not include the OS page cache. Unloading does not
guarantee an immediate RSS drop because the allocator can retain freed pages.

**Disk** distinguishes logical file length from allocated filesystem blocks
(`st_blocks * 512`), grouped into residual codes, durable journal, vector rows,
routing and other files. It counts the collection directory without following
symlinks; external source datasets and categorical sidecars outside that directory
are not included. Scans are cached for 15 seconds and invalidated by UI writes.

**Legacy cells** report record assignments, including copies of a vector across cells.
Counts and slots for a loaded legacy index come from a synchronized native snapshot
and require O(number of cells) memory, not O(number of documents). An unloaded
collection uses the persisted fission descriptor snapshot. Its allocated vector
count comes from `live.rows` plus the frozen base, rather than the fission record
counter, which also includes updates. Deleted IDs remain in this unloaded count.
Cell descriptors and vector-row counts can come from different moments while an
external process is writing; load the index for synchronized live measurements.

**Search timing** displays engine time and wall time. Single-index legacy
playground searches include temporary context setup. Vector workspace/pattern
searches reuse bounded native contexts and report queue/setup/native time
separately; mapped searches reuse their collection sessions.
It excludes document-vector lookup and HTTP
transport. The available OS/device cache is used; this interactive display is not
a cold-cache benchmark. Direct IO and code-read counters are shown. Highly
selective existing filters may use the engine's exact-filter path, so zero
residual-code reads is a valid result.

## Local access

The default bind is loopback. Data APIs reject unexpected local Host headers,
cross-origin mutations and non-JSON mutations. An optional `FISSIONDB_API_KEY`
protects data APIs; the UI requests it and keeps it in browser session storage.
A network bind requires an API key. Collection paths are resolved and restricted
to the configured roots. Removing an entry never recursively deletes a directory.

The UI shell is served by the same HTTP process as its API. Static assets are
included in the Python package. No Node runtime or frontend build is required.

## Validation

`tests/test_console.py` exercises real creation, insertion, filtered search,
current-vector retrieval after updates/deletes, cell snapshots, unload, catalog
persistence, file accounting, path boundaries, API keys, and responsive inventory
while a load job is blocked. Browser QA covers the real 10M cell histogram and
pagination, a filtered Playground query, creation, insertion, unloading and
catalog removal. The 10M index is registered but not loaded automatically.

## Mappings, Console DSL and Discover

The sidebar exposes three independent workspaces in addition to index management:

* **Mappings** (`#mappings`) shows declared fields, types, required flags and the
  vector contract for a name pattern. It works on unloaded indexes and reads only
  mappings and small headers. Legacy indexes explicitly show an unknown model and
  no typed mapping; no schema is inferred from their tags or vector dimension.
* **Console DSL** (`#console`) keeps query text, raw JSON parameters and the last
  response in memory while navigating. VECTOR, TEXT/BM25 and HYBRID examples,
  Ctrl/Cmd+Enter, a result table and a JSON response panel use the real query API.
  Parameters and vectors are not put in navigation URLs or browser storage.
* **Discover** (`#discover`) browses documents by index pattern. A WHERE expression
  and clickable filter chips are combined with AND on the server. The field list
  selects table columns; a cell value can become a filter; the inspector opens a
  complete document. Filters can be handed to the DSL console without executing
  a search or generating an embedding implicitly.

For example, select `articles-*` and enter:

```text
category = "science" AND published_at >= :since
```

with raw JSON parameters `{"since":"2026-11-01T00:00:00Z"}`. Field names and
operators must match the declared mappings. Numeric chips use JSON literals;
large integers and microsecond timestamps keep their exact decimal value.

Discover requires explicitly loaded indexes. Mapped collections can be browsed
across a pattern; a legacy index can be browsed alone, with string-tag equality or
IN filters. Mixed legacy/mapped selections and unsupported legacy type operations
fail explicitly. Browsing does not load the 10M benchmark or convert an index.

`GET /api/mappings?pattern=articles-*` returns per-index mappings and aggregate
field compatibility. `POST /api/documents/query` accepts `index_pattern`, `filter`,
raw `parameters_json`, `filters` (`field`, `op`, raw `value_json`), `limit` (1..200)
and an opaque `cursor`. The response includes rows, exact `filter_values`, fields,
`next_cursor`, timing and scope. Pagination is by index name then document ID;
it is live, not a snapshot spanning pages. Cursors bind the selection and filters.

Only page counts are displayed: there is no hidden corpus count or facet scan.
Mapped browsing has a shared SQLite instruction/time budget and a 2 MiB response
budget; expensive filters fail with an explicit error rather than pretending an
incomplete scan is a complete result. Legacy tag materialization has its existing
native cost, disclosed by the response scope. These administration timings are
not vector-retrieval benchmark measurements.

Validation of these workspaces is recorded in
[the console qualification](validation/console-discover-20261126.md).

## Legacy Documents tab

The **Documents** tab provides a paginated table with selectable metadata columns,
a native JSON `where` filter, a starting-ID control and 25/50/100/200 row pages.
Click a row to inspect its reconstructed metadata JSON, native tags and the first
16 dimensions of its current vector. No document text is fabricated when only
embeddings were stored. Unloaded indexes must first be loaded.

The `AnchorIndex.documents(start_id=0, limit=50, where=None)` API seeks by ascending
active document ID and skips deleted ranges using bitmap cardinalities. A small
page bitmap intersects the existing tag postings. It does not scan vector rows
or allocate a corpus-sized document array. The existing filters still use their
ordinary temporary Roaring bitmap allocations. Metadata is reconstructed only
for the selected page; browser state contains at most its current page.

The existing tag encoding does not preserve original JSON types, the distinction
between a singleton list and a scalar, or list order. Consequently values are
returned as stored strings, multiple distinct values as a list, and presence-only
fields as an empty list. Internal numeric range-bucket tags are hidden from the
metadata columns but retained in the inspector's raw-tag view. No full original
`_source` document can be recovered if it was never stored.

Document API routes:

* `POST /api/indexes/<id>/documents` with optional `start_id`, `limit`, and `where`.
* `GET /api/indexes/<id>/documents/<doc_id>` for metadata and vector preview.

Pagination is cursor-based and live; it is not a multi-request point-in-time
snapshot. Concurrent updates may affect subsequent pages. The metadata buffer
is capped at 16 MiB; exceptionally large pages must use a smaller row limit.
Fields in the sidebar are those observed in pages read during the current view,
with at most 200 retained field names and eight visible metadata columns.

![Document table](images/documents.png)

![Document inspector](images/document-inspector.png)

## Mapped collections and index patterns

The console now ships with the mapped `Collection` runtime as well as the
live `AnchorIndex` runtime. API creation with a mapping and no engine option
continues to use `Collection.create`; `engine:"anchor"` explicitly selects Fission
live with persisted ordered metadata. The creation dialog defaults to Fission live;
loading recognizes `collection.json` without opening it just to list indexes.
The overview shows the mapping, pending mutations and accepted/published
watermarks. Upsert and delete return durable receipts; **Publish changes**
explicitly publishes the next batch. The playground supports vector, BM25 and
hybrid retrieval with the collection's exact typed filters. Search budgets for
this runtime are chosen at collection opening; the legacy budget controls are
not silently applied to a different engine.

The catalog filter is a case-sensitive name glob using `*` and `?`. Both rows
and totals describe the resolved selection. Disk totals count each local
`(device,inode)` once, including shared hardlinks; symlinks are not followed.
Loaded native allocations are reported separately from total process RSS.
SQLite containers include text, metadata and live vector payloads; their bytes
are not falsely attributed to residual files or to independent RAM per index.

`POST /api/search` accepts `pattern`, `mode`, `vector`/`text`, `where` and
`top_k`. The default catalog admits two searches globally. Native pattern
search uses one shared worker and reuses a bounded pool of contexts across
requests. `--search-workers` (1..16), `--search-contexts` (1..256) and
`--max-searches` (1..16) configure explicit ceilings. Actual context capacity is
`min(search_contexts, loaded_native_indexes * search_workers)`. Each native
context uses one CPU thread. These are counts, not a process/page-cache RAM cap;
use a cgroup for a total memory cap. At most 64 native indexes may be loaded in
the group, and at most 64 indexes may be selected. Each result includes `index`, `index_id`, document `id` and score.
Same-model vector results merge by exact reranked score. Unknown embedding
contracts, incompatible mappings, duplicate selected names and unavailable
indexes fail explicitly. Unload/flush/pack drains the native group before
maintenance and a subsequent search recreates it. Native per-index read/write
locks protect live mutations; there is no atomic snapshot across indexes. The
mapped Collection branch retains its existing lifecycle guards. These controls
do not establish maximum service QPS. Short ANN windows fail closed when
exhaustion cannot be proven; an old native library without `anchor_query_snapshot`
must be rebuilt from the current source for short/empty pattern results.

`POST /api/query` accepts the small query language and parameters:

```json
{"query":"FROM \"news-*\" SEARCH VECTOR(vector=:v) WHERE category=\"science\" LIMIT 10",
 "parameters":{"v":[0.1,0.2]}}
```

The vector in this abbreviated example must be replaced with a complete vector
of the declared dimension. Mapped collections also support TEXT and HYBRID
patterns. The coordinator pins every selected snapshot and sums document count,
token count and query-term frequencies. Native BM25 uses these common statistics
for both scoring and block bounds before selecting candidates. Hybrid retrieval
merges the dense and lexical branches globally, then applies one RRF. Unsupported
tokenization or an older native library fails explicitly rather than falling
back to incomparable local scores. Per-index snapshots remain consistent through
publication, but do not provide an atomic transaction spanning all collections.

Browser editors send raw `parameters_json`, `document_json`, `metadata_json`, `where_json` or
`vector_json` strings for server-side JSON parsing. This avoids rounding int64
values through JavaScript `Number`. Responses render integers outside the safe
JavaScript integer range as exact decimal strings. This is a display convention,
not a change to the API's numeric types. Typed metadata is normalized, including
UTC-microsecond timestamps; it is not a byte-for-byte original document export.

## Vector workspace

The **Vecteurs** view separates a single write/inspection target from the search
pattern. It accepts a pasted query vector, top K, category equality and ISO-8601
date bounds (inclusive start, exclusive end), plus exact raw JSON filters. Both
category/date field names are editable. A typed timestamp must have been declared
when the Fission live index was created. Pattern budgets apply only to native
Fission indexes; incompatible models/dimensions or mixed engines are rejected.
Every hit retains its source index and ID, and **Open** loads the full vector and
metadata into the editor.

Fission live inserts allocate IDs. Updates require an existing non-deleted ID
and replace the vector and **all** metadata. Delete requires typing the ID again
in the browser and shows the exact target index. Native insert retries retain
an idempotency key while the draft is unchanged; pending writes cannot be
submitted again after navigating away and returning. Drafts are memory-only;
reloading the page loses them. Unknown outcomes after a page reload must be
resolved by checking the target before submitting a fresh insertion.

Mapped Collection writes use explicit IDs and operation IDs, and display
**accepted / publication required** rather than immediate visibility. The
publish button starts a background publication job; its completion is visible in
the catalog. The UI does not wire the delayed immutable-generation replica
prototype into the mutable console and makes no 458 ms / billion-vector claim.

Additional native endpoints:

* `POST /api/create`: `engine:"anchor"`, dimension/model mapping and scalar fields;
  text fields require `engine:"collection"`.
* `POST /api/indexes/:id/update`: `doc_id`, `vector` (or `vector_json`), complete
  `document` (or `document_json`).
* `POST /api/indexes/:id/delete`: `doc_id`; repeating deletion of the same allocated
  native ID is harmless. It does not remove index files.
* `POST /api/indexes/:id/insert`: supports `metadata_json` and an
  `idempotency_keys` array alongside existing `vectors` / `metadata` inputs.
* `GET /api/indexes/:id/documents/:doc?vector=full`: returns up to 1024 vector
  components plus a `document_json` string for lossless int64 editing. Timestamps
  are canonical UTC microseconds. The full-document reconstruction is unavailable
  for multiple text fields because the stored concatenation loses their boundaries;
  the UI requires a complete replacement supplied by the operator.

These operations use the existing authentication, origin, allowed-root and
8 MiB request protections. Loopback remains the default bind.

## Physical deletion

Removing an index from the catalog still retains its files. Physical deletion
is a separate two-step operation:

1. `POST /api/indexes/delete-preview` with `pattern` returns a five-minute token,
   the exact index list and allocated disk bytes. Every selected index must be
   unloaded, with no pending administration job.
2. `POST /api/indexes/delete-confirm` with that token and `confirmation:"DELETE"`
   deletes that frozen list. Indexes created later that also match the pattern
   are not added to the selection.

Tokens are single-use and bounded in number. Directory identity is rechecked,
collection roots and overlapping registered directories are refused, and native
writer locks are acquired before deleting any member. Deletion uses a temporary
rename and verifies the moved inode before a symlink-safe recursive removal.
A changed directory, an external writer or a missing lock fails explicitly.
The operation is not an atomic transaction across directories: an IO failure
can leave earlier deletions complete and a later deletion unfinished. Refresh
the inventory and inspect a leftover `.fission-delete-*` directory after an
interruption; do not treat it as a completed backup or silently remove it.

Validation includes the real HTTP lifecycle, multi-index score merge, bounded
admission, hardlink accounting, frozen deletion selection, path replacement,
external writer exclusion and exact int64 editors. A skewed two-shard BM25 corpus
matches one physical union in both IDs and exact scores, including metadata
filters, live updates and missing terms. Browser QA used temporary
64d mapped collections and verified both vector pattern search and a hybrid
query filtered by `revision=9223372036854775807`.

![Hybrid query with exact int64 filtering](images/console-hybrid-int64.jpg)
