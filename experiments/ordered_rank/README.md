# Experimental exact ordered-rank BSI (a5)

The sidecar replaces repeated construction of ordered base-metadata predicates
from large portable-Roaring prefix postings. It does not change ANN settings,
category/date semantics, vector IDs or the live overlay.

The builder reads **actual full-value leaf postings**, sorts their canonical
sortable uint64 values, and assigns ranks1..D; rank0 means missing. It proves
leaf disjointness and the equivalence of every existing ordered prefix to its
leaf union. The shared binary contract is [format.h](format.h). Data are grouped
by65536 IDs: a presence bitmap followed by rank bit0, bit1, etc. With365 distinct
values and1B IDs the file is1,250,144,256 bytes, including headers, dictionary,
checksums and partial-block padding. No synthetic metadata formula or benchmark
query contributes to its contents.

## Native activation and scope

Compile `FISSIONDB_EXPERIMENTAL_ORDERED_RANK` with the existing experimental
filter-profile/cache flags. The default product does not activate this path.

### Build from a clean checkout

After installing the normal native build dependencies (C compiler, OpenMP,
liburing, CRoaring, xxhash, pthreads and libcurl development files), build the
current a7 feature set into a new output file:

```bash
python3 experiments/filter_native/build.py \
  --variant ordered-parallel --output /tmp/fission-serving/libfissiondb_anchor.so
export FISSIONDB_ANCHOR_LIBRARY=/tmp/fission-serving/libfissiondb_anchor.so
PYTHONPATH=scripts python3 scripts/serve_anchors.py --help
```

The helper compiles only repository sources, records source hashes and compiler
flags next to the library, and refuses to replace an existing output. It does
not use private `work/` snapshots. This is a build of the current code, not a
claim of reproducing the exact historical benchmark binary. The ordered-rank
builder is also self-contained: run `python3 experiments/ordered_rank/build.py
--help` for the required source postings and output paths.

The cache, fusion, serial-BSI and parallel-BSI tests compile their corresponding
macro variants lazily into temporary directories. Test-only allocation failure
uses the `ordered-fault` variant; never use it for serving. Start normal native
tests after `make product` with `PYTHONPATH=scripts python3 -m pytest`.

The reusable base-tag builder and ingestion auditor are published as
`scripts/build_base_tags.py` and `scripts/audit_ingest_journal.py`; their CLI
inputs are explicit. No benchmark database or private corpus is needed for the
small correctness fixtures.

```
int anchor_index_experimental_ordered_rank(AnchorIndex *index,
                                         const char *path,
                                         uint64_t max_shared_bytes);
```

Call before creating any query context. Return0 means success; -1 means refusal.
A NULL path disables the sidecar. Activation verifies the source binding,
header/dictionary/block checksums, dictionary ordering, rank bounds, presence
and zero tail bits. The mapping is read-only. Source and sidecar identities are
checked before reading mapped query metadata; subsequent changes fail closed.
The operating contract requires immutable files during use; the identity
checks are point-in-time checks, not a guarantee against a privileged process
concurrently changing memory-mapped files.

One configured field is accelerated. A homogeneous OR group of canonical
ordered prefixes is compiled to intervals in the actual dictionary. Adjacent
intervals merge. A single merged interval, including an empty one, uses BSI;
discontinuous groups, mixed fields/categories or unsupported syntax retain the
exact original path. Group output remains a Roaring bitmap. The existing
caller then removes current metadata replacements, adds current live tags,
and intersects groups. New live values outside the frozen dictionary remain
visible through that unchanged live path. Vector replacement, deletion,
Fission and reopening do not rewrite the sidecar.

The hot comparator branches once per bound bit and processes1024-word arrays,
allowing vectorized bitwise loops. It uses approximately40KiB stack scratch,
plus output bitmap allocations and a bounded prefix-interval array.

## Memory and opening

The **entire mapping size plus its native descriptor is included in
`anchor_index_bytes`**, regardless of residency. Its page-cache charge belongs
to the measured cgroup. The intended comparison uses a256MiB immutable posting
cache, a2.5GB query budget **inclusive of shared index memory**, and a4GB total
cgroup. The previous1GB inclusive query budget cannot hold this BSI and is not
silently bypassed. All these byte limits are separately reported.

Activation reads and verifies the sidecar before served queries, so its opening
cost must be reported separately and its page cache included in peak memory.
The measurement begins with targeted cache eviction/mincore checks, then opens
and activates the index within the measured cgroup. This is not a guarantee of
4GB memory for arbitrary concurrent clients or additional fields.

## Diagnostics

```
int anchor_query_experimental_ordered_rank_stats(AnchorQuery *query,
                                                uint64_t out[12]);
```

A valid successful snapshot is required; invalid/failed contexts are rejected
without touching output. All fields are uint64; times are nanoseconds:

| Offset | Meaning |
|---|---|
|0|version1|
|1|mapped shared bytes plus native descriptor; zero when unattached|
|2|homogeneous eligible OR groups|
|3|groups actually accelerated, including empty intervals|
|4|eligible groups using exact fallback after interval compilation|
|5|blocks scanned by accelerated evaluation|
|6|**logical plane-byte upper bound**, entire block span per scanned block|
|7|interval compilation time|
|8|BSI evaluation/output time|
|9|sum of base predicate cardinalities before live corrections|
|10|one-time sidecar activation/verification time, repeated as context information|
|11|nonempty intervals before merging|

Offset6 is **not physical I/O** and can exceed actual input touched: a full
range uses presence without visiting rank planes. RSS/cgroup counters describe
actual memory. Existing20-field filter,12-field cache and8-field fusion getters
remain unchanged. The internal C `AnchorFilterProfile` is52 uint64 fields in
this build; direct ctypes callers must allocate52, not40 or32. Public search
callers use separate fixed-size getters. Version/shared/open fields are filled
even for an allowed-ID query or a context without an attached sidecar.
