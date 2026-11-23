# Partitioned retrieval, replicas and resource allocation

Status: design plus a tested score reducer in `scripts/fissiondb/federation.py`.
This is **not a deployed cluster or a network replication protocol**. Local
parallel query sessions are [measured separately](validation/qps-distributed-20261123.md). The current bounded
live overlay remains responsible for atomic text/vector/metadata publication.

## Merge partitions by score; fuse retrievers by rank

For disjoint partitions of the same vector collection, each shard searches
with the same query, embedding model, normalization and exact rerank metric.
The coordinator merges the returned cosine scores in descending order, with a
stable document-key tie break. It does not apply RRF between shards.

For example, shard A returns scores 0.99 and 0.98, and shard B returns 0.20.
The global top two are both from A. RRF between the two shard lists would give
both local winners rank 1, discarding the useful score gap.

For exact local rankings, local top K from every shard contains the global top
K: a document below local rank K already has K better documents in its own
shard. This property does not fix candidates missed by ANN routing. A new
partitioning or probe allocation still needs recall measurements. Return K
from **each** shard, not K divided by the number of shards.

For hybrid retrieval, the intended pipeline is:

```text
one selected replica per logical shard
  ├─ dense candidates, reranked in a common cosine space
  └─ lexical candidates, ranked with common BM25 corpus statistics
        ↓
merge all dense lists → global dense window Wd
merge all lexical lists → global lexical window Wl
        ↓
one RRF over those two global windows → top K
```

Do not merge already fused local RRF top tens. That truncates candidates before
their global ranks are known. The rank windows remain explicit quality/cost
settings; exact merging of truncated windows is not exact full-corpus RRF.

Rerank exact vectors locally on each shard, then return document keys, scores
and snapshot identity. The coordinator needs no corpus vectors or anchor copy.
Fetch document payloads only for the final hits. Fan-out can be pruned using an
explicit partition key or an exact metadata exclusion; an approximate router
that skips shards needs its own recall validation.

BM25 is the difficult part: document count, average document length and term
document frequencies must describe the same global corpus, with the same
tokenizer and score formula. Local BM25 scores from independent TextIndexes
are not automatically comparable. Gathering query-term statistics before
retrieval adds a round trip; a versioned aggregate manifest avoids that round
trip but must specify which published per-shard epochs it covers. Any BMW
pruning bounds must also be safe for those global statistics. Re-scoring only
the locally selected top K afterward cannot recover candidates already pruned.
**External global statistics are not yet supported by our TextIndex/BMW API.**

This distinction follows established distributed retrieval practice:
[Elastic's distributed term statistics explanation](https://www.elastic.co/blog/practical-bm25-part-1-how-shards-affect-relevance-scoring-in-elasticsearch)
and [global branch reduction before RRF](https://www.elastic.co/docs/reference/elasticsearch/rest-apis/reciprocal-rank-fusion).

For independent indexes using different embedding models, scores cannot be
compared just because both are named cosine. RRF is a useful explicit fusion
policy there, to be evaluated on relevant queries. It is not a guarantee of
unchanged recall. Documents use `(collection, local_id)` keys; overlapping
versions of one logical document must be resolved before fusion.

Within one collection, the uint32 IDs must remain unique across its shards;
do not renumber each shard from zero. Different collections can reuse IDs
because their namespaces differ. A future larger global ID scheme would need
an explicit mapping at the engine boundary.

The reducer validates query/scoring-contract declarations, sorted bounded
windows, one response per expected shard, unique document ownership and pinned
per-shard snapshot tokens. Missing shards fail explicitly. A declared contract
is not proof that a remote worker followed it. Transport, authentication,
timeouts, RPC scheduling and distributed snapshots are outside this helper.

## Replicas serve requests; they are not extra ranking sources

A replica is another copy of the **same shard**. Normally select one healthy
replica per shard for each query. Querying every copy and fusing duplicates
wastes CPU/IO and can reward duplicate documents or expose stale versions.
Load balancing should account for in-flight work, recent service time and
published freshness, not just count machines.

The proposed first replication contract is a single writer per shard:

1. Bootstrap from an authenticated immutable-base manifest and a consistent
   text/live snapshot at a published watermark.
2. Replicate an ordered, durable logical mutation stream with leader epoch,
   operation ID, document revision and canonical vector/text/metadata payload.
3. Replay idempotently and publish the complete hybrid generation atomically
   on each replica. Advertise accepted and visible watermarks separately.
4. A query may request a minimum **per-shard** visible watermark. The router
   chooses a sufficiently current copy, waits within its deadline, or reports
   that freshness is unavailable. Sequence numbers from different shards are
   not comparable and do not create a global transaction.
5. Rejoin by checking the immutable manifest and replay range; if the required
   journal history was compacted, bootstrap a new consistent snapshot.

The current experimental binding contains local file paths/device/inode
identities, and the cascade header binds the exact vector file identity.
Copying those files to another host is therefore not sufficient: replication
needs a portable content manifest and an explicit, validated local rebinding
step. Keeping the same immutable cells also keeps ANN behavior comparable
between replicas; an independently rebuilt partition must be revalidated.

Acknowledgement policy must be explicit: primary-only durable acknowledgement
can lose acknowledged writes if that primary is permanently lost before
replication. Waiting for a durable quorum has a different latency/availability
cost. Publishing on all replicas is a third, stronger requirement. Do not label
the existing local SQLite WAL as replicated storage.

Automatic failover additionally needs leader election and fencing (for example
a consensus-backed control plane). Promoting a second writable process without
fencing the former primary risks conflicting revisions. Until this exists,
there is no claim of automatic failover or a production distributed service.
Our 1–5 minute freshness target makes asynchronous replay practical, but does
not itself solve durability or leader election. See also
[Qdrant's distinction between write and read consistency](https://qdrant.tech/documentation/scaling/consistency-guarantees/).

## Use several query sessions per replica before duplicating its RAM

Each local replica should share immutable anchors, cell directories and
metadata directories among query sessions. Each session owns its native IO
ring, buffers and query scratch; each hybrid request pins its own SQLite WAL
read snapshot. Publication remains a separate serialized writer. Bound the
number of active sessions and the admission queue independently.

More sessions can overlap IO and use additional cores. They cannot increase a
single SSD's physical bandwidth, nor make one CPU execute four CPU-bound
queries simultaneously. Multiple processes on the same SSD also share that
bottleneck and usually duplicate more user-space memory. Replicas on different
machines/disks add independent capacity and availability at a higher cost.

Sharing applies to sessions reading the **same** immutable index. Distinct
loaded indexes still need their own representative/directory state; sum that
state across the node. A request fanning out to two indexes consumes both
searches' resources. The local single-index QPS measurements below must not be
advertised as the throughput of an unmeasured two-index distributed query.

The sizing model to measure is:

```text
RAM ≈ shared index state + shared cache budget
    + concurrent sessions × (private IO buffers + query scratch)
    + bounded ingest/publication buffers + process overhead

QPS is limited by the smallest of:
    available CPU / CPU-seconds per query
    available disk bandwidth / physical bytes per query
    available IOPS / physical IO operations per query
```

These are bounds, not throughput predictions: overlap, queueing, read size,
cache behavior and memory reclaim change the effective service time. Ingest
competes for CPU and IO even when it owns a separate core. Use a bounded
background budget and prioritize search when its latency objective is exceeded.

## Measurement contract

Measure local saturation and useful capacity separately. Closed-loop workers
show attainable completion throughput at a fixed concurrency; an open-loop
arrival test is needed to establish a latency SLO and bounded-queue rejection
behavior. Neither `1 / median_latency` nor a single fast query is maximum QPS.

Record fixed corpus, query mix, filter selectivity, recall, windows/probes,
native SIMD backend, CPU affinity, active sessions, total cgroup memory and
swap limit. Measure p50/p95/p99 end-to-end, queue time, execution time, CPU
seconds/query, physical bytes/query, RSS/PSS, total cgroup peak and reclaim/OOM
events. Keep opening/preload separate. The same query must return the same
IDs/scores regardless of worker count on an unchanged snapshot.

The initial local matrix is 1/2/4 sessions on 1/2/4 comparable GB10 cores, with
a 1 GB total-memory budget; a 2 GB diagnostic is a separately labeled point,
not a replacement for a failed 1 GB run. Use unfiltered, date-filtered and
category+date hybrid queries. These measurements do not include RPC latency,
cross-node failover, live ingestion or the cost of global BM25 statistics.
