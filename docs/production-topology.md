# CPU, storage, indexes and reader replicas

Select concurrency from measured latency and recall on the actual corpus. Adding
reader handles to one SSD does not add storage bandwidth. A logical shard holds
a distinct part of the corpus; a replica holds the same part and should be
selected once per request. Querying every replica duplicates work and hits.

The current native product supports bounded pattern search, exact category/date
filters and live CRUD through `AnchorSearchGroup` and the console. Replica
placement, network transport and distributed snapshots are not provided by that
local scheduler. The delayed writer/reader publication experiment is a separate
path with a measured freshness window, not a distributed failover service.

## Available hardware and measured choices

The GB10 has one local NVMe for the 113M workload. Its separate DEEP1B corpus is
on a USB SSD. Scaleway has two NVMe devices behind RAID1; they were not exposed
as two independently placed data volumes. Neither layout was changed. No result
below establishes scaling to an arbitrary number of independent NVMe drives.

The [113M reader topology audit](validation/fission-topology113m-20261206.md)
measured the same 64 held-out queries twice per case, with category/date predicates,
a 4 GB total cgroup, no swap, fixed 12288/400 search budgets and exact CPU affinity.
All six cases returned exactly the same IDs and scores, at 98.90625% recall.
There was no simultaneous ingestion in this topology experiment.

| Latency / throughput choice on this GB10 | QPS | p95 | Total peak RAM |
| --- | ---: | ---: | ---: |
| 1 CPU, 1 reader, 1 client | 3.293 | 345.720 ms | 1.422 GB |
| 2 CPUs, 2 readers, 2 clients | 4.726 | 470.020 ms | 1.749 GB |
| 4 CPUs, 4 readers, 4 clients | 5.120 | 944.905 ms | 2.385 GB |

The first configuration is the observed option below 400 ms in this experiment.
The others trade latency for throughput. Replicas share immutable files and
kernel cache here. Their RAM and storage numbers must not be extrapolated to
independent machines, distinct file copies, or a changing live corpus. Retained
cache timings also do not establish cold-start latency.

## Choosing X drives, Y CPUs, Z shards and G replicas

Measure the following for each representative query/filter class, under
simultaneous ingestion when the service will ingest concurrently:

1. CPU time per complete request, including filters, routing and merge.
2. Bytes and I/O requests on each physical storage device, including rerank and
   writes/compaction. Separate preparation and cache eviction from serving.
3. Served latency, caller-visible queue time, accepted QPS and overload rejects.
4. Exact-oracle recall, filtering correctness, update/delete visibility and the
   worst observed age of published data.
5. Whole-service cgroup peak including writer, readers, loaders and file cache.

CPU and device budgets give upper bounds, not a performance prediction. With
`cpu_seconds` per request, CPU capacity cannot exceed `Y / cpu_seconds`. For a
device with measured sustainable bandwidth `B` and request read volume `b`, its
bandwidth bound is `B / b`; IOPS, write traffic and latency can impose a lower
usable throughput. An application must also retain headroom below its
measured saturation point to meet p95 at variable arrival rates. The published
closed-loop tests do not establish an open-loop overload SLO.

Place shards so that one frequent pattern does not concentrate all its reads on
one device while other devices are idle. Place replica copies on independent
failure domains when failover is required. A shared file with several readers
can save memory locally, but adds no storage or failure isolation. Keep only
one chosen replica of each logical shard in a query group.

Preserve search quality when changing partitioning. Splitting the original probe
and rerank budgets equally across shards reduced recall in the measured small
test. [Global routing](multi-index-native.md) improved a clustered frozen case,
but it remains experimental, refuses live overlays and did not outperform the
monolith. It is not the default live pattern implementation. Exact union merging
does not make independently built ANN candidate sets identical to a monolith.

## Product controls

The console exposes `--search-workers`, `--search-contexts` and `--max-searches`.
The group reuses persistent single-thread native contexts and bounds work across
all selected indexes and callers. Start from the latency-qualified concurrency
and increase it only with a new measured workload. Requests beyond admission
are rejected instead of accumulating an unbounded queue.

`context_memory_bytes` is a context allocation budget. Use a cgroup for the full
service RAM cap and `MemorySwapMax=0` when validating a no-swap requirement.
Verify `/proc` affinity and `cpu.max`: `AllowedCPUs` alone proved ineffective in
this host's user systemd hierarchy. CPUQuota controls aggregate CPU time, not
which physical cores are used.

The [standard product integration](validation/product-integration-20261206.md)
passed 409 tests and an installed-wheel CRUD/pattern smoke test. These correctness
checks do not qualify distributed availability, failover, or sustained production
load. The [console operations guide](console.md) describes authentication,
request limits, exact integer/date values, idempotency and publication behavior.
