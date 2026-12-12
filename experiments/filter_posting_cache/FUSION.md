# Experimental per-container filter fusion (a4)

Enable `FISSIONDB_EXPERIMENTAL_FILTER_FUSION` in addition to the posting-cache
and frozen-filter-profile flags. The standard product remains unchanged.

Each OR group pins its immutable posting inputs, then merges all containers for
one high16 ID block into an 8192-byte local bitmap. It emits ARRAY containers
for at most4096 values and BITSET containers otherwise. Metadata replacements
are removed once from that group; current live tags are then added; groups are
intersected in the original order. No query, category/date semantics, ANN route,
probe count or rerank setting changes.

The immutable cache remains explicitly capped at1,000,000,000 bytes for the
comparison. This candidate adds a fixed268,435,456-byte reserve for references,
the local block, and **retained uncached decoded inputs**. Actual allocated
container capacities plus conservative allocator overhead determine admission.
The ordinary one-payload read/decode temporary remains separate: an input that
cannot fit the retained reserve is freed inside acquisition before falling back
to the original exact lazy union. That attempted read and any repeated fallback
read are both counted. Output group/filter memory, query context, page cache and
all native allocations remain subject to the unchanged4,000,000,000-byte cgroup.
This does not establish a4GB bound for concurrent clients.

`anchor_query_experimental_filter_fusion_stats(AnchorQuery*, uint64_t out[8])`
returns diagnostics only for a valid successful snapshot. It rejects NULL,
failed or invalid contexts without writing output. Fields are:

1. version (1);
2. retained scratch cap in bytes (268435456);
3. maximum charged retained scratch in this query;
4. successfully fused OR groups;
5. eligible groups that fell back (including preflight/admission failures);
6. ARRAY values visited by fusion;
7. BITSET words visited by fusion;
8. fusion compute time in nanoseconds (including abandoned attempts).

Single-input/alias-only groups use the normal path and are not fallback events.
The existing20-field filter and12-field cache getters are unchanged. The direct
internal `AnchorFilterProfile` C structure has40 uint64 fields in this build;
ctypes callers of the internal profiled-live-filter function must allocate40,
not32. Normal public query callers use the separate getters.

Cold payload reading remains necessary and this design does not promise a
latency gain. The failed a3 cache-only latency comparison remains preserved.
