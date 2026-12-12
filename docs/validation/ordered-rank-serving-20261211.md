# Ordered-rank serving: API and HTTP integration

The ordered-rank filter is available through `AnchorIndex` and `serve_anchors.py`
with an explicit native library and sidecar. Configuration happens before query
contexts are created. The ordinary constructor defaults remain unchanged.

The qualified a7 library is
`work/production-scale-20261211/filtering/native-a7/libfissiondb_anchor.so`,
SHA-256 `b563bc9255c2ae755280beb7cebc60bdb9947b68693df172dda90b477fae9139`.
Its source snapshot, compiler flags and hashes are preserved in the same
directory. The previous Python files are preserved byte-for-byte under
`work/production-scale-20261211/filtering/product-integration-a7/before/` for
reproducing the completed benchmark and CRUD checks.

## Qualified scope

The completed native benchmark used DEEP1B: one billion 96-dimensional vectors,
synthetic categories and timestamps, one NVMe, four GB of cgroup memory, no swap,
four CPU cores for BSI filtering and one thread for ANN/residual search. Probes
remained 2048 and rerank 400. Across 128 validation measurements, median served
latency was 315.250 ms and p95 was 436.528 ms; dense recall@10 was 98.59375%.
The 400 ms p95 target remains unmet. IDs, score bits and candidates matched the
reference campaign. These timings exclude activation and are native search
timings; they do not qualify HTTP latency, concurrent clients or ingestion rate.

The separate 1B CRUD check passed insertion, vector replacement, metadata
replacement, deletion, no resurrection, packing and reopening. The production
API/HTTP integration was then checked on a small native fixture, including HTTP
insert/update/metadata/delete/search and reopening. Proofs are linked below.

## Python API

Set `FISSIONDB_ANCHOR_LIBRARY` **before importing** `fissiondb`. The library is
loaded once per Python process; changing this environment variable afterwards
does not replace it.

```python
from fissiondb import AnchorIndex

index = AnchorIndex(
    index_dir, base_path, residual_dir=residual_dir, live_dir=live_dir,
    ordered_fields={"published_at": "timestamp"},
    fission_cell_capacity=64,
    ordered_rank_path=sidecar_path,
    ordered_rank_memory_bytes=1_500_000_000,
    ordered_rank_threads=4,
    metadata_cache_bytes=268_435_456,
    auto_compact_bytes=0,
    auto_pack_bytes=0,
)
try:
    with index.context(nprobe=2048, rerank=400, threads=1,
                       memory_bytes=2_500_000_000) as query:
        ids, scores, stats = query.search(
            vector, top_k=10,
            where={"bench_group2": "g0", "published_at": {
                "gte": 1704067200000000, "lt": 1735603200000000}},
        )
finally:
    index.close()
```

`use_ordered_rank(path, memory_bytes=...)`, `set_ordered_rank_threads(1..4)` and
`cache_base_metadata(bytes)` also configure an open index, after all query
contexts are closed. `use_ordered_rank(None)` detaches the sidecar and
`cache_base_metadata(0)` disables the posting cache. `ordered_rank_threads`
reports the configured count; `metadata_search_configuration` reports the
explicit reservations and currently owned native index bytes, not RSS.

Invalid sidecars, source binding changes, checksum failures and unsupported
native capabilities fail explicitly. A constructor failure closes the partially
opened index. Configuration cannot change under an existing context.

## Start the HTTP service on the qualified host

This command reuses the already prepared **private CRUD overlay**. It is not run
automatically by this integration. It requires the other campaign workers and
writers to have exited. The index, vectors, residuals, base postings and sidecar
remain immutable; subsequent HTTP mutations append to this overlay's live state.

```bash
FISSION_REPO=/home/chatelet/.codex/worktrees/0e30/FissionDB
FISSION_DATA=/home/chatelet/fission-production-scale-20261210/deep1b
FISSION_NATIVE="$FISSION_REPO/work/production-scale-20261211/filtering/native-a7/libfissiondb_anchor.so"

systemd-run --user --unit=fission-ordered-rank-serving \
  --property=MemoryMax=4000000000 \
  --property=MemorySwapMax=0 \
  --property=CPUQuota=400% \
  --property='AllowedCPUs=5-8' \
  --property='CPUAffinity=5 6 7 8' \
  --setenv="FISSIONDB_ANCHOR_LIBRARY=$FISSION_NATIVE" \
  --setenv="PYTHONPATH=$FISSION_REPO/scripts" \
  --setenv=OPENBLAS_NUM_THREADS=1 \
  --setenv=OMP_NUM_THREADS=1 \
  --setenv=FISSIONDB_INGEST_THREADS=1 \
  /usr/bin/python3 "$FISSION_REPO/scripts/serve_anchors.py" \
  --index "$FISSION_DATA/index" \
  --base "$FISSION_DATA/base.f16bin" \
  --residual-dir "$FISSION_DATA/residual" \
  --live-dir "$FISSION_DATA/crud-a2/live" \
  --ordered-rank-path "$FISSION_DATA/ordered-rank-published_at-a5.bin" \
  --ordered-rank-memory-bytes 1500000000 \
  --ordered-rank-threads 4 \
  --metadata-cache-bytes 268435456 \
  --memory-bytes 2500000000 \
  --workers 1 --nprobe 2048 --rerank 400 \
  --fission-cell-capacity 64 \
  --auto-compact-bytes 0 --auto-pack-bytes 0 \
  --host 127.0.0.1 --port 8080
```

CPU IDs 5–8 are the qualified GB10 allocation; choose actual available cores on
another host and qualify that deployment separately. Four BSI workers are
configured explicitly by the API, independent of the default OpenMP setting.
The resource envelope is a total process cgroup limit, not a promise that an
arbitrary number of contexts or concurrent writers fits within it. The 2.5 GB
context limit includes the shared BSI mapping; the 256 MiB posting-cache budget
is explicit. The sidecar itself occupies 1,250,144,256 bytes.

The listener is local. `GET /health` checks readiness after sidecar verification
and context creation. Existing mutation endpoints remain available:

| Endpoint | JSON fields |
|---|---|
| `POST /search` | `qvec`, optional `top_k`, `where`, `allowed_ids` |
| `POST /insert` | `vec`, `metadata`, optional `idempotency_key` |
| `POST /update` | `doc_id`, `vec`, `metadata` |
| `POST /metadata` | `doc_id`, `metadata` |
| `POST /delete` | `doc_id` |
| `POST /pack` | `{}` |

The service reloads the overlay's saved ordered-field schema. Timestamp integer
values are exact microseconds. Automatic packing/compaction is disabled in this
profile; explicit packing remains available. Live replacements and deletions
are applied on every search. An ordered predicate unsupported by the sidecar
uses the existing exact posting filter; such fallbacks can have different
latency. New live timestamp values remain searchable without changing the
immutable dictionary.

## Proofs

- Native readiness: `work/production-scale-20261211/filtering/ready-a7.json`.
- Native correctness: `work/production-scale-20261211/filtering/correctness-a7.json`.
- 1B CRUD: `work/production-scale-20261211/crud/ordered-rank-a7/report.json` and
  `ordered-rank-terminal-a7.json`.
- Product changes, original files and test results:
  `work/production-scale-20261211/filtering/product-integration-a7/`.

The product integration does not rebuild or overwrite any benchmark library,
sidecar, source snapshot or completed proof.
