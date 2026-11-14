# Immutable page-graph experiment

This is an isolated research prototype, not the production retrieval path.
It reorganizes a fully checkpointed, append-only, two-assignment, 512-bit residual
index into 8 KiB pages containing at most 64 original records. It does not read
original vectors during construction. It never changes the source collection.
The current fixture is 10 million 768-dimensional vectors, internally rotated in
1024 dimensions, with 18,320 live cells.

Format 4 builds the graph in the geometry of the actual residual score. If `a`
is the rotated unit anchor and `s` is the residual sign vector padded with zeros,
the linear proxy is `(beta - gain * dot(a,s))*a + gain*s`. Page means are normalized
and encoded relative to their own cell. The inline link stores this descriptor
and the destination cell; its query score uses the production residual kernel.
Partitioning uses all 1024 proxy coordinates.

The preceding experimental formats omitted the correction term and/or tail.
They are rejected by this reader. Their failed navigation experiments must not
be presented as measurements of the corrected geometry. The original record
scoring and exact reranking remain unchanged.

Construction uses a temporary int8 proximity graph, bridge links between the two
assignments of each document, and sequential reachability links. Retrieval keeps
only anchors, a bounded query-weight cache, and page visitation/frontier state
in RAM. It uses O_DIRECT plus io_uring for pages and exact vector reranks.
There is no ingestion, deletion, filtering, or crash-recovery support here.
The fixture reader assumes no delete/update records; it is not a replacement for
normal engine opening/recovery.

## Validation

```
python3 -m pytest -q tests/test_page_graph_math.py tests/test_page_graph_prototype.py
```

The tests verify residual algebra, full-page retrieval with a restricted rerank
pool against the production engine, checksum rejection, the page-read budget,
and absence of source changes. io_uring requires an environment permitting it.

`run.py build --output NEW_DIRECTORY` refuses an existing output. `run.py query`
uses the same exact ground truth as the production reference. The query options
include `--mode reference` and optional `--diagnostic`; diagnostic timings must
not be mixed with performance timings. Queries 0–63 are development queries;
any selected final configuration must be checked on queries 64–511.

The current graph does not beat the production engine at matched recall. See
`docs/validation/page-retrieval-20261114/` for raw development measurements.
