# Experimental disk-backed text retrieval

`TextIndex` adds Python API support for lexical BM25, metadata-filtered text
retrieval and reciprocal-rank fusion with the native vector engine. It requires
Python's SQLite library with FTS5 enabled; no additional Python package is needed.
SQLite FTS5 supplies the reference C scorer, tokenizer, compressed positional
postings, document lengths and WAL transactions. An optional **Block-Max WAND**
projection accelerates top-k search and is maintained during live ingestion.
It has a Python reference evaluator and an optional **native C evaluator** loaded
as an SQLite extension. Both use the same disk projection, tokenization, score
arithmetic and reader transaction. Text/metadata publication remains in SQLite.
There are no HTTP text endpoints or claims of production readiness or
100M-document text performance.

## Memory and storage

The default `cache_bytes=128*1024**2` is divided among one writer and a fixed
pool of four readers. Four concurrent searches share this total budget; they do
not each receive a 128 MiB cache. Connections have private caches and can cache
the same pages; the sum of their configured targets stays within the budget.
Multiple `TextIndex` objects each have their own budget.

The cache setting is a SQLite cache target, **not a hard bound on process RSS**.
SQLite bookkeeping, FTS tokenization, Python objects and query workspaces are
additional. `mmap_size=0` avoids an implicit unbounded mmap working set and
`temp_store=FILE` lets large temporary sorts spill to disk. Filesystem cache must
also be counted: use a memory cgroup with swap disabled to enforce a total bound.
No process-global SQLite heap limit is changed behind the application's back.

Prepared SQL statements use memory outside the page-cache setting. Each reader
therefore retains at most 16 prepared statements (writer: 64). Fallback metadata checks
use a fixed 128-ID SQL template, including partially filled posting blocks.
This avoids caching a separate large filter program for every candidate-count
variant. These bounds are separate from the page-cache budget and do not prove
operation under a particular total-memory ceiling without measurement.

Ingestion consumes an iterator in transactions limited to 256 documents and
approximately `batch_bytes` UTF-8 payload bytes (default 1 MiB). This is a payload
bound, not a heap bound. A document plus metadata that exceeds the budget is
rejected. Python inputs and SQL/tokenizer allocations have overhead. The caller
must also stream its inputs rather than build a corpus-sized Python list.

Text, term statistics, postings and metadata indexes live on disk. Original text
is retained once in the external-content `documents` table to support correct
FTS5 updates/deletions; FTS5 postings also store positions. The optional BMW
projection adds positionless compressed postings alongside FTS5 rather than
replacing it, so it increases storage.
Metadata uses disk B-trees, not a resident bitmap for every word. IDs are stable,
so vector-cell fission neither duplicates nor rewrites the text index.

## Text and metadata

```python
from fissiondb import TextIndex

with TextIndex('/data/text.sqlite', cache_bytes=32*1024**2) as text:
    # Same stable IDs as the vector index; no automatic ID assignment here.
    text.upsert_batch([
        (0, 'Une batterie au sodium pour le stockage',
         {'language': 'fr', 'year': 2024}),
        (1, 'Lithium battery research',
         {'language': 'en', 'year': 2023}),
    ])
    ids, scores, stats = text.search(
        'batterie sodium', top_k=10,
        where={'language': 'fr', 'year': ('range', 2020, 2025)})
    text.delete(1)
```

Scores are positive BM25 values (higher is better). FTS5's default parameters
are k1=1.2 and b=0.75. Corpus statistics remain global under metadata filtering;
filters do not redefine IDF for the filtered subset. Filters are evaluated before
the top-k limit. Ordinary fields support equality, lists of alternatives,
conjunction across fields, and existence. They also accept `{"eq": value}`,
`{"in": [values]}` and `{"exists": True}`. Regex is explicitly unsupported here.
Native vector metadata still consumes its existing RAM; this addition does not
migrate it to disk.

### Exact ordered fields

Declare exact comparison fields at creation or while an existing index is empty:

```python
with TextIndex('/data/ordered-text.sqlite', cache_bytes=32*1024**2,
               ordered_fields={'published_at': 'timestamp',
                               'price': 'float64', 'revision': 'int64'}) as text:
    text.rebuild_block_max()
    text.upsert(42, 'Batterie au sodium', {
        'language': 'fr', 'published_at': '2026-01-01T00:00:00Z',
        'price': 19.5, 'revision': 9007199254740993,
    })
    ids, scores, stats = text.search('sodium', where={
        'published_at': {'gte': '2026-01-01T00:00:00Z',
                         'lt': '2027-01-01T00:00:00Z'},
        'price': {'lt': 20}, 'language': {'eq': 'fr'},
    })
```

`int64`, finite `float64` and `timestamp` use one exact eight-byte sortable BLOB
per present document/field in `ordered_values`. No decimal quantization is
performed. Timestamps are signed UTC microseconds; strings/datetimes require an
explicit timezone and at most six fractional digits. Conversion uses integer
arithmetic, including before the Unix epoch. Dates/integers never pass through
a float. Signed zeros compare equally, and finite subnormal floats are retained.

Conditions support `gt/gte/lt/lte/eq`, aliases `>`, `>=`, `<`, `<=`, `==`, and
inclusive `{"range": [lower, upper]}`. Conditions on the same field are ANDed.
Reversed bounds match nothing; they are never reordered. An empty condition `{}`
matches any present value. Missing fields and ingested `None` never match
comparisons. Omit a bound for an open interval; `None` is not a bound.
Non-finite floats, booleans, naive dates, integer overflow and integer-to-float64
conversions that lose precision are rejected. Predicates remain bounded SQL
comparisons, even for an interval spanning the entire int64 range.

Declarations persist on disk. Omit `ordered_fields` on reopening to use the
saved schema. An explicit differing declaration is accepted only while no
documents remain. The schema is version 2 when ordered fields are enabled, so
older writers refuse to open it; stop older-version processes before changing
the schema. Current handles detect a schema change by another handle and require
reopening, while already-established read transactions retain their old snapshot.
Ordered fields cannot also have a `FloatSpec`.

To accelerate enumeration of documents within a date or numeric interval, build
the optional covering index explicitly on an existing schema-2 text index:

```python
with TextIndex('/data/ordered-text.sqlite', cache_bytes=32*1024**2) as text:
    created = text.build_ordered_index()
    # True: created now. False: the exact index was already present.
```

This creates `ordered_values_by_range(field,key,doc_id)`. The native metadata
streams can then seek a field's bounded key interval and obtain document IDs
from the index. Opening and searching never trigger its construction. Existing
schema-2 databases remain usable without it; their ordered eligibility streams
may scan `ordered_values` instead. A declared ordered schema and its storage are
required. A conflicting object, partial index or different definition using the
reserved name is rejected rather than silently accepted or replaced.

Construction is a physical access-path change in one transaction. It leaves the
format version (`PRAGMA user_version=2`), logical generation, stored values and
BMW projection unchanged. It serializes writers while existing WAL readers
retain their snapshots. On success, SQLite maintains the index during subsequent
upserts and deletions, including metadata-only changes. An interrupted build
rolls back. A closed or stale-schema handle rejects the operation.

The index adds a disk entry per present ordered document/field and adds work to
later writes. Building it reads and sorts existing values and can consume
temporary disk/WAL space; schedule this explicit operation accordingly. SQLite's
configured cache remains a target rather than a total-memory bound. No build
latency, ingestion-rate or memory guarantee follows from the existence of this
API; measure these costs under the deployment's cgroup and storage limits.

Undeclared fields retain the earlier encoded-key behavior: tuple ranges
`('range', low, high)` support the legacy nonnegative integer/date domain, and
floats require persisted `FloatSpec(decimals)`. This legacy path quantizes floats
and reorders reversed tuple bounds. Use declared ordered fields for the exact
comparison semantics shared with the static cascade. Unknown comparison
dictionaries on undeclared fields are errors. A query may bind at most **4,096
total metadata parameters**, combining legacy keys, field names and ordered bounds.

Query input is literal words, with `mode='any'` (OR) or `mode='all'` (AND).
SQL and FTS operators are never interpolated from user input. The tokenizer is
`unicode61 remove_diacritics 2`; this is not language-specific stemming or a
multilingual linguistic analyzer. The API currently exposes neither phrases nor
proximity operators, despite storing positions.

Text and its metadata update atomically in the same SQLite transaction. WAL
readers retain a consistent snapshot while the writer commits. Repeating an
upsert replaces the text and all metadata for that ID. `delete()` is idempotent.
An iterator failure rolls back the current ingestion transaction; completed
batches remain committed, reported by `TextBatchError.committed`. Retrying the
same stable IDs is safe. A low-level I/O/COMMIT error may have an uncertain
outcome; reopen and reconcile IDs rather than treating the count as an exactly
once guarantee. WAL checkpointing can be delayed by long-running readers;
`checkpoint()` is passive and does not promise a fixed WAL size.

## Block-Max WAND

Enable the derived projection once, either on an empty index before ingestion
or on an existing text corpus:

```python
with TextIndex('/data/text.sqlite', cache_bytes=32*1024**2) as text:
    build = text.rebuild_block_max(block_size=128)
    text.upsert(2, 'Nouvelle batterie au sodium', {'language': 'fr'})
    # Additions, replacements and deletions now update BMW automatically.
    ids, scores, stats = text.search('batterie sodium', top_k=10)
    # For paired measurements, force the requested path (no silent fallback):
    reference = text.search('batterie sodium', backend='fts5')
    accelerated = text.search('batterie sodium', backend='block-max-wand')
```

### Native evaluator

Build the optional local extension with SQLite development headers installed:

```sh
make text-native
# If headers are outside the system include path:
# make text-native SQLITE_CFLAGS=-I/path/to/sqlite/headers
```

Then explicitly configure its absolute path:

```python
with TextIndex('/data/text.sqlite', cache_bytes=32*1024**2,
               native_library='/opt/fissiondb/libfission_text_bmw.so') as text:
    # The projection must already exist, or be initialized/rebuilt once.
    ids, scores, stats = text.search('batterie sodium',
                                    backend='block-max-wand-native')
```

This C implementation executes WAND iteration, block decoding, scoring, the
top-k heap and bounded metadata checks. It uses `sqlite3_context_db_handle`, so
all reads occur on the caller's existing SQLite connection and transaction; no
second database connection or CPython pointer access is used. The Python binding
checks the projection generation and arithmetic profile in that same snapshot,
normalizes terms with the canonical tokenizer, and validates the bounded binary
request/response. The low-level SQL function is an internal interface, not a
way to bypass those checks or supply user-written SQL filters.

The extension is loaded only from the configured local path, on each reader,
and extension loading is disabled afterwards. There is no compilation during
queries. Build without fast math and with `-ffp-contract=off`: fused operations
are explicit where the installed SQLite scorer requires them. Python and native
BMW use the same format-3/4 postings, including mutable tails; changing the
evaluator does not rebuild or copy the text index.

Each term has a disk-resident document frequency and TF/document-length extrema.
Posting blocks contain varint-coded document deltas, term frequencies and
document lengths. Separate headers contain each block's extrema and document-ID
ranges, so a skipped block need not load its payload. Bounds and IDF are computed
at query time using that transaction's current document count and mean length;
changes to those global statistics do not require rewriting old blocks. The evaluator uses WAND
pivots, local block bounds and a bounded top-k heap. It preserves BM25 ordering
and breaks equal scores by ascending document ID; it does not truncate a
candidate list to approximate the answer.

The evaluator keeps query terms, one decoded block per term and a bounded top-k
heap. A current native library can additionally prepare exact metadata eligibility
once, inside the same read transaction and timed search. Category groups stream
document IDs from the existing covering `metadata_by_key` index. Ordered groups
use the covering range index when `build_ordered_index()` has been called;
otherwise they scan `ordered_values`. Query execution creates neither index nor
migration.
Each group is ORed internally, then groups are intersected in C.

Eligibility arrays use at most **32 MiB total per active query**, separately from
SQLite caches and native cursors. A bitmap uses `(max_live_id + 8) // 8` bytes;
multiple groups reuse one equally sized scratch bitmap. Dense IDs 0..999999 need
125,000 bytes for one group or 250,000 bytes for an intersection. The bound uses
the maximum ID, not the number of documents. A single sparse group can use a
bounded sorted uint32 array instead. Sparse multi-group plans and arrays that
exceed the cap discard materialization and retain exact candidate filtering;
they never truncate the eligible set. Four simultaneous materializing searches
may therefore require up to 128 MiB for these arrays, in addition to other memory.

On corpora of at least 4,096 documents, queries whose unique term frequencies
bound the lexical candidates at 1,024 or fewer also retain candidate filtering.
This avoids preparing a broad metadata set for a rare lexical term. The bound
is the sum of DFs for OR and their minimum for AND; it does not alter BM25 DF/IDF.

The Python reference, older native libraries and native fallback batch up to
128 posting IDs and cache at most 1,024 booleans per query. Wide encoded ranges
test the candidate's bounded metadata keys. No path loads the full vocabulary,
postings or allowed-ID Python set. Blocks default to 128 postings and support
sizes 16–1024. SQLite caches and temporaries remain subject to the memory
accounting above; the eligibility cap alone is not a total-memory guarantee.

Native filtered stats expose `filter_mode` (0: not prepared, 1: bitmap, 2: sparse
list, 3: exact fallback), `filter_prepare_rows`, `filter_prepare_bytes` (peak
array allocation, including a discarded attempt), `filter_prepare_us`, and
`filter_checks`. `filter_blocks` counts fallback SQL batches. These counters
are available through the additive native filter protocol; the original
three-argument protocol and response remain supported. Eligibility is freed at
query end, so updates/deletions become visible according to the next read snapshot.

The bound uses maximum term frequency and minimum document length. These may
belong to different documents, making the bound conservative. Heterogeneous
blocks receive an outward floating-point rounding margin; identical operands
preserve exact ties and early termination. Bounds are never quantized. A small
deterministic probe detects the installed SQLite scorer's fused versus unfused
arithmetic, and an unsupported runtime/profile uses FTS5. Unicode normalization
uses the same SQLite tokenizer; literal words that become multi-token phrases
also use FTS5 because positions are required.

`backend='auto'` is the default. With `native_library` configured and a supported
projection/query, it prefers native BMW. Without that option it retains Python
BMW for broad lists and FTS5 for ASCII queries whose estimated posting count is
at most 512. This is an execution-cost heuristic, not a relevance cutoff.
Automatic mode reports its FTS5 fallback when the projection/profile/query is
unsupported. Forced `block-max-wand` and `block-max-wand-native` modes fail
explicitly rather than silently switching backends. The returned `backend`
and `fallback_reason` identify the actual path.
BMW additionally reports `blocks_decoded`, `posting_bytes`, `blocks_pruned`,
`candidates_scored` and seek counts. `posting_bytes` counts compressed payloads
decoded, **not physical disk bytes** or all SQLite page reads.

### Incremental publication and recovery

Format 4 maintains BMW inside each text write transaction. The writer tokenizes
only the old and new versions of changed documents using FTS5, streams net
posting changes into a temporary disk table, then patches the affected blocks.
This handles repeated IDs within a batch as well as sparse/out-of-order IDs.
Each term has at most one partial block in a compact, disk-backed mutable table.
For increasing IDs, new compressed deltas are appended without decoding the old
postings. A full block is sealed once in the main posting store; its pages are
not rewritten by ordinary appends. These small mutable blocks are searched
alongside the sealed blocks in the same snapshot. Edits and deletions still
patch the affected block. Blocks split at the configured posting limit; empty
blocks are removed. There is no growing unindexed backlog to scan.
Metadata-only changes do not rewrite postings. Global count, token total and
per-term document frequencies update in the same transaction as text, metadata
and compressed blocks. Readers see either complete committed version through
SQLite WAL, including when a different `TextIndex` handle performs the write.

No background full rebuild or ever-growing query-time delta is required. A
successful `upsert_batch()`, `upsert()` or `delete()` leaves BMW immediately
usable for the new generation. Existing readers keep their prior consistent
snapshot. Rollback/process termination before commit preserves the old text
and postings together. Writes through arbitrary SQL outside this API are not
supported. The native vector store remains a separate transaction.

The writer's Python state is limited to one document, one affected block plus
at most one ingestion batch (256 documents), and term-level counters. The
staged postings and vocabulary remain in SQLite. `last_update` in
`stats()['block_max_projection']` reports touched terms, blocks read/written and
the block-patching duration; it excludes tokenization and commit time. Additional
counters distinguish `tails_written`, `blocks_sealed`, `sealed_blocks_rewritten`
and `posting_rows_decoded`. The `live_transactions` counter tracks incremental
commits since initialization. `stats()` uses the transactional document count
when BMW is valid, or the small FTS5 docsize table before it exists; it does not
walk the text content to count documents.

Per-block extrema are recomputed when the block changes. Global extrema retain
conservative historical limits after deletions. This preserves correctness but
may weaken global pruning after substantial churn; a manual rebuild can tighten
them and repack underfilled blocks. It is not required for correctness or after
each addition. Performance on a long-lived, heavily edited corpus still needs
measurement. FTS5 and the positionless BMW copy both consume disk space.

An existing **format-2** snapshot projection needs one explicit
`rebuild_block_max()` migration to the current format. A valid format-3 live
index only needs `upgrade_block_max()`: it moves the last partial block of each
term into the compact mutable table without retokenization or rebuilding all
postings. This is also done automatically once on the first write if omitted.
Readers can continue using a format-3 snapshot during migration. These initial
operations hold the writer transaction; WAL readers retain their prior view.
Normal format-4 mutations do not call the full rebuild. Missing/old/inconsistent
projections still produce an
explicit fallback in automatic mode and an error in forced BMW mode. The
execution and unsupported-query fallback rules above still apply.

`stats()['block_max_wand']` reports matching format and generation; the search
path also checks runtime arithmetic and query support. Initial `build_seconds`
measures work before COMMIT, not commit/checkpoint time. Long-lived readers can
retain WAL pages, so peak disk use may exceed the closed database size.

## Hybrid search versus mandatory text filtering

For hybrid retrieval, lexical search must contribute documents that vector
retrieval missed. The following runs both retrievers, applies metadata to both,
and fuses their bounded lists. It does not rescore text only within vector hits:

```python
# text: TextIndex; q: an AnchorQuery on the matching vector collection.
# No cross-store writes may occur during this operation.
ids, scores, stats = text.hybrid_search(
    q, query_vector, 'batterie sodium', top_k=10, rank_window=100,
    where={'language': 'fr'})
```

`rank_window` controls the vector list and must be at least `top_k` and no larger
than the native context's rerank capacity. Optional `lexical_window` controls the
lexical list independently, between `top_k` and 10,000; omitting it retains the
symmetric `rank_window` behavior. Returned statistics record both windows.
Returned scores are RRF scores, not cosine/BM25 values. RRF
operates on the independently retrieved lists (constant 60 by default). It does
not guarantee the top-k of a hypothetical fusion of complete corpus rankings.
Lexical and vector calls currently execute sequentially; total hybrid latency
includes both retrievals and fusion. Increasing `lexical_window` (or
`rank_window` when the lexical window is omitted) increases lexical work.
Reducing it can change the fused ranking, so compare with a fixed larger-window
reference and measure latency and recall together. Exact BM25 equivalence,
approximate-vector recall, fidelity to a chosen RRF reference and relevance
against human judgments are different metrics; none implies the others.

### Immutable cascade bridge

`experiments/residual_cascade/hybrid_api.py` supplies `StaticCascadeQuery` for the
1024-dimensional immutable cascade, using the variable-top-k `sc_query_where_k`
entry point. It retrieves the requested vector rank window rather than fusing
only the historical fixed top10. It retains native filtering, O_DIRECT and the
optional page reader. Add that experiment directory to `PYTHONPATH` to import it.

Before binding, verify that lexical and vector document IDs refer to exactly the
same source passages and metadata. Equal document counts are insufficient.
Record the text generation after that verification, together with the vector
source identities. The constructor requires that recorded generation and corpus
size; `TextIndex.hybrid_search` rejects a changed text generation **before vector
search**. It does not automatically rebind after writes.

The bridge opens named category and ordered columns. `category_maps` maps lexical
category values to native uint32 codes: mappings must be one-to-one, immutable
after construction and within the column's cardinality. Category existence
requires a complete mapping. Unknown mapped values match nothing. Ordered type
declarations must match the text index exactly; their strict bounds and missing
semantics match the SQLite BLOB predicates. Legacy `FloatSpec` mappings do not
silently substitute for these exact fields.

An immutable cascade handle accepts one search at a time and rejects simultaneous
use. Multiple handles consume additional vector-index memory; the text cache
pool does not make vector memory shared automatically. This binding is suitable
for a verified immutable snapshot, not independent live writes to the two stores.

When words are a mandatory predicate, the older `AnchorQuery` supports the
separate selective bridge below. `StaticCascadeQuery` does not expose its
`allowed_ids` interface:

```python
ids, scores, stats = text.search_filtered_vectors(
    q, query_vector, 'batterie sodium', mode='all', top_k=10,
    where={'year': ('range', 2020, 2025)}, max_filter_ids=10_000)
```

This enumerates the complete matching ID set before passing it to the native
candidate-admission filter. If it exceeds the configured limit, it raises
`TextFilterTooBroad` **without running vector search or silently truncating**.
The hard API ceiling is 100,000 IDs. Empty predicates are rejected. A native
streaming intersection for broad predicates is still needed; no claim is made
that this bounded bridge handles every text filter at scale.

## Cross-store consistency and current scope

Text/metadata writes within SQLite are atomic, but **SQLite and the native vector
journal are separate stores**. The bridges do not automatically capture native
inserts, updates, metadata changes or deletes. The application must keep IDs,
metadata, FloatSpecs and deletions synchronized and serialize cross-store writes
against hybrid queries. A SQLite snapshot alone is not a shared vector/text
snapshot. The wrappers are suitable for a coordinated application or quiescent
benchmark, not arbitrary independent concurrent writes to both stores.

Consequently text is opt-in, not silently added to `AnchorIndex`, the HTTP service
or its native backup protocol. Back up the text database separately using
SQLite's backup facility or after closing/checkpointing it; do not copy only the
main SQLite file while its WAL contains commits. Atomic integrated publication,
recovery and backup across the two stores remain product integration work.

## Validation

### Physical posting layout

The native evaluator can still wait on many small reads if sealed payloads are
scattered across SQLite pages after incremental ingestion. The offline experiment
`experiments/lexical_cascade/compact_payloads.py` prepares a byte-identical control
copy and a second copy whose sealed payloads are grouped by term. It remaps block
references in one transaction and verifies every other stored table unchanged.
The original remains intact. It requires a quiescent, checkpointed source and
space for both copies; this is not automatic live maintenance.

On the measured 1M corpus the transaction takes 12.24 s, with 206.61 s total
including copies and complete proofs. No VACUUM is used, so the reorganized file
grows from 2.719 GB to 3.137 GB with old pages available on its free list. The
fast hybrid setting improves from 482.55 to 109.11 ms median with per-query
lexical eviction, without changing any result. Its RRF agreement is 94.844%;
the stricter setting reaches 97.656% at 221.75 ms. These quality measures must
not be interchanged with exact BM25 or human relevance. See the report below
for the paired protocol, memory accounting and limits.

The current [BM25 and hybrid validation report](validation/bm25-hybrid-1m-20261122.md)
records the source mapping, measured backends, rank windows, recall definitions,
memory limits and latency protocol. Historical synthetic timings are not a
substitute for that real-corpus measurement.

After building the optional extension (and the vector library for AnchorQuery
integration tests), run:

```sh
PYTHONPATH=scripts OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 \
FISSIONDB_TEXT_NATIVE_LIBRARY="$PWD/libfission_text_bmw.so" \
python3 -m pytest -q tests/test_text.py tests/test_text_bmw.py \
    tests/test_text_bmw_live.py tests/test_text_filter_memory.py \
    tests/test_text_bmw_native.py tests/test_text_ordered.py tests/test_text_ordered_index.py
```

Tests independently recompute BM25 and compare Python, native C and FTS5 within
the same snapshot. They cover OR/AND and Unicode normalization, exact scores and
ties, sparse uint32 IDs, zero-token documents, local block pruning, filters before
top-k, bounded protocol inputs, malformed postings, unsupported arithmetic,
updates/deletes and concurrent old/new snapshots. Ordered-field tests cover
int64 extremes, finite float64 extremes/subnormals, UTC offsets and microseconds,
missingness, strict/reversed intervals, atomic mutation, schema persistence,
native BLOB parameters and parity with the static range encoder.

The static cascade bridge additionally checks real rank windows, metadata
mapping, generation binding and refusal of mismatched schemas. Passing those
tests establishes behavior on the fixtures, not a hardware-independent latency
or relevance guarantee. The Python reference and FTS5 paths remain available
for controlled comparisons, fallback and diagnosis.
