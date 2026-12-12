# Filtered residual I/O experiment

Disabled in every ordinary product build. Enable only with
`FISSIONDB_EXPERIMENTAL_FILTERED_RESIDUAL_IO`; no Python API or file is created
implicitly. This is a local immutable sidecar experiment, not a latency claim.

The native calls are `anchor_index_experimental_build_ids(index, path)` and
`anchor_index_experimental_enable_ids(index, path)`, before creating contexts.
The query opt-in is `anchor_query_experimental_filtered_ids(context, 1)`.
The builder uses `O_EXCL`, preserves incomplete files, and writes the valid header
last. It reads frozen residual records only; it never edits source records,
metadata, live journals, references or routing.

V1 stores a 4096-byte header, ordered uint32 IDs in padded 4096-byte pages and a
XXH64 checksum per page. Its topology fingerprint, source inode, device, size,
mtime and ctime identify one local residual file. It is intentionally not portable
across copies: rebuild locally. Header and checksum-array checksums protect their
contents, ID-page checksums are verified on each use, source/sidecar identities
are checked around the query, and every selected record ID is checked before scoring.
An integrity error fails the query; it never silently falls back.

Filtered, fixed-probe, O_DIRECT queries first read ID pages, then only code pages
containing eligible records. Records crossing a page boundary select both pages.
Scoring retains the original cell/record order, candidate heap and exact rerank.
Live insertions, vector overrides, metadata changes and tombstones keep their
existing semantics. Small filters may already use the native exhaustive shortcut
before reaching this reader.

Candidate a7 retains each eligible record position during the first ID scan,
then scores only those positions. It does not scan every ID or evaluate its
filter a second time. Positions occupy a worst-case `4*floor(res_capacity/72)`
byte suffix of the existing aligned ID allocation; this and the page flags are
charged to `block_limit` before any work. All existing cleanup paths release the
single allocation. Insufficient scratch still selects the original reader.

The a7 read-plan threshold is fixed at **16 KiB**: selected ranges separated by
at most four 4096-byte pages within one original contiguous cell read are joined.
It never joins different cells or reads a trailing gap without another selected
page. Extra bytes and traversed pages are counted, even when those pages contain
no eligible record. The tradeoff must be measured again; the earlier a5/a6
comparisons are preserved and do not establish an a7 latency improvement.

Unfiltered, buffered, adaptive, unsupported-direct-I/O or insufficient-scratch
queries use the original reader. Hashes are counted in index-owned memory and
ID/page-selection/eligible-position scratch in the query budget. `AnchorStats.bytes` counts both
ID and code requested bytes. The 11 cumulative diagnostic counters are: scratch bytes,
queries, fallbacks, ID requests, ID bytes, ID entries, code requests, code bytes,
code pages read (including coalesced gaps), skipped code pages, integrity failures.
Byte counters retain aligned request lengths; a final EOF page may complete with
fewer bytes, which is independently checked by the existing completion logic.
Small-filter direct
shortcuts never enter this reader and therefore do not increment its counters.

The first implementation drains ID/code waves before reuse. It trades bytes for
IOPS and does not overlap those waves with scoring. A measured comparison must
establish whether it helps a given selectivity and device. No 113M or 1B benefit
is asserted by the fixture tests.

Validation: `python3 -m pytest -q tests/test_filtered_residual_io.py` exercises
bitwise IDs/scores/candidate parity, one/many-cell waves, page boundaries, sparse
filters, CRUD/reopen, immutable-source binding, payload/header/checksum corruption,
and memory-budget fallback. io_uring must be allowed by the execution environment.
The a7 tests also verify the fixed gap threshold and cell boundary with all
4096 twelve-page masks, check requested-page accounting against an independent
plan, and verify that the owned position allocation is charged and freed.

The optional candidate-signature call returns ordered routed-cell and pre-sort
heap XXH64 values plus heap/probe counts. Each search clears it first; small
exhaustive shortcuts return all zeros. Qualification compares signatures only
for queries that actually entered the residual reader.
