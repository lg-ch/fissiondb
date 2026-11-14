# Residual cascade experiment

Measured on the 10M/768d GB10 fixture: **256 bits, pool 4,000, 1,536 cells,
400 reranks** gives 35.97 ms median and 96.7578% recall versus 59.32 ms and 96.9531%
for the current scan, with 77.70 MB versus 149.38 MB read. Pool 8,000 gives 42.74 ms
and 96.9336% recall. These are two repeats of 512 queries, including 448 held-out
queries. [Full results and limitations](../../docs/validation/retrieval-cascade-10m-20261114.md).
The prototype is not integrated into production ingestion or search.

This prototype tests whether fewer disk bytes can be read while preserving the
recall of the existing exhaustive cell route. It retains the same anchor route,
the existing 512-bit residual codes and their coefficients, and the exact rerank.
Only candidate selection between routing and reranking changes. It is an
experiment, with no recall or latency guarantee.

The source collection is opened read-only and locked against ingestion. Building
writes a new directory and never replaces or modifies source cells. Querying
uses `O_DIRECT` for experiment files and the source vector log. Build and query
are separate processes so build allocations are not included in search RSS.

## Layout and scoring

The prefix size is selected at compile time and recorded in the file format:

| Prefix bits | First-stage bytes | Secondary bytes | Secondary sign bits |
| --- | ---: | ---: | ---: |
| 128 | 20 | 64 | 384 |
| 256 | 36 | 48 | 256 |

The first-stage record contains stored float16 beta/gain and the original prefix
sign bits. Its secondary record contains the source-vector offset, document ID,
remaining sign bits, and four reserved bytes. IDs and offsets are therefore read
only for shortlisted assignments.
Records stay contiguous within each cell; metadata identifies the two extents.
There are no new vectors, new cells, or new residual quantization during this
conversion.

For the existing two-assignment 10M collection, payload storage is therefore
20M × (20 + 64) = 20M × (36 + 48) = 1.68 GB, plus per-cell alignment and metadata. This does not
include the original exact-vector log, which is reused for the final rerank.

For query `q`, anchor `a`, rotated query/anchor `qr, ar`, and original signs `s`,
the first stage estimates the full score as:

```
qa = dot(q, a)
w = qr[:512] - qa * ar[:512]
score_prefix = beta * qa + (512 / bits) * gain512 * dot(w[:bits], s[:bits])
score512 = beta * qa + gain512 * dot(w, s)
```

The implementation uses the existing quantized query weights and their scale.
Multiplication by four for 128 bits, or two for 256 bits, compensates for retaining
one quarter or one half of the terms. It
is a statistical estimator under coordinate exchangeability; the fixed prefix
of a fixed seeded rotation is not an unbiased estimator for every individual
query or document. In particular, a larger pool may recover candidates lost
by that estimate, but finite pool sizes do not guarantee identical recall.

`--prefix-scale` overrides that multiplier at query time, without rebuilding.
For example, compare `--bits 128 --prefix-scale 2` and `--prefix-scale 3` with
the default factor 4. These smaller factors reduce the contribution of the
noisier prefix estimate relative to the anchor term. They may improve or worsen
the shortlist and must be measured; the full 512-bit scorer and exact rerank
remain unchanged. The driver records the effective multiplier in each query
row and summary, including the default `512 / bits`. Accepted factors are finite
and nonnegative.

Search scans the same requested cells as the reference route. It keeps a pool
of 2,000, 4,000, 8,000, or 16,000 first-stage assignment records, fetches their
remaining bits, and recalculates the original 512-bit score. It then chooses
400 distinct documents for exact reranking. Pool sizes count assignments, so
two assignments of a document can consume two pool positions.

Secondary retrieval can amplify reads: a 48- or 64-byte record needs an aligned
disk read, and scattered candidates may span many pages. A 4 KiB page holds
exactly 64 records in the 128-bit variant. In the 256-bit variant, 48-byte records
can straddle page boundaries, so both pages are fetched and the record is
reconstructed. Requests for the same page are deduplicated. Report actual
submitted bytes and `/proc/self/io` bytes, not just secondary record size × pool. A bandwidth saving
in the first stage can be lost to secondary reads or additional IOPS. This is
precisely what the experiment must measure.

## Running

Use a new output directory on the benchmark disk, wait until other heavy jobs
finish, and use the same CPU, query set, probes, and rerank count for both modes.
The driver does not start benchmarks automatically.

```sh
python3 experiments/residual_cascade/run.py build --output /path/to/new-cascade
python3 experiments/residual_cascade/run.py query --output /path/to/new-cascade --mode reference --name reference --cpu 17 --count 64 --probes 1536 1024
python3 experiments/residual_cascade/run.py query --output /path/to/new-cascade --mode cascade --name cascade --cpu 17 --count 64 --probes 1536 1024 --pools 2000 4000 8000 16000 --reference-results /path/to/new-cascade/reference.jsonl
```

Use `--bits 256` on both build and query commands to test the longer prefix in a
separate output directory. The default is 128. A library reports its compiled
prefix length through `rc_bits()`; the driver checks it, and the C opener rejects
the opposite disk format. Older metadata version 1 and provenance without a
`bits` field mean the original 128-bit layout and remain readable by its new
128-bit library. Existing files are never rewritten to change their format.

`--source`, `--queries`, `--truth`, and `--library` override their defaults.
The default source is the existing 10M Qdrant checkpoint. `--cpu` must identify
an allowed CPU. Existing output directories are rejected at build time;
existing query result names are rejected instead of being overwritten.
Pools must contain at least twice the requested rerank count because assignment
records may contain the same document under two cells.

Each JSONL row records returned IDs and scores, exact-ground-truth recall,
latency, physical read bytes, and C stage counters. Optional reference
comparison records equal ranked IDs, equal ID sets, equal ranked scores, and
recall difference for the same query/probes/rerank tuple. Summary JSON includes
median/p95, mean stage timings and bytes, process RSS and cgroup memory before
and after opening, and checkpoint/library hashes. Opening time is reported
separately from query latency. Cgroup counters may include other processes in
the same cgroup, so controlled runs should use an isolated group.

Keep failures and partial outputs for diagnosis. A small pilot is a screening
test; confirmation requires a larger query set and repeat runs with alternating
reference/cascade order. Accept the cascade only after checking recall and exact
result differences, disk bytes, IOPS, latency, and memory together.
