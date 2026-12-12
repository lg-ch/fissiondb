# Native multi-index qualification — 2026-12-06

The live product now has a reusable bounded pattern-search coordinator. A
separate opt-in native experiment can allocate one probe budget across frozen
banks. The full contract, examples and measured tables are in
[multi-index-native.md](../multi-index-native.md).

## What is qualified

`AnchorSearchGroup` uses persistent per-query native contexts, one executor
shared across admitted requests, bounded context retention, exact category/date
filters and deterministic namespaced top-k merging. Tests cover admission,
concurrent readers, drain-before-close, failures without partial success,
updates/deletions and exact union ranking against a physically merged fixture.
The console uses this standard path for its live CRUD/search workspace.

The measured native budget grid used 32,768 generated 64-dimensional vectors,
eight additional inserts, updates and deletions. With budgets256/400 per index,
recall@10 was97.578125% for the monolith and100% for two/four true shards. Dividing
both budgets uniformly lowered recall to95.859375%/93.515625%. On homogeneous
pinned GB10 CPU masks, four workers/four callers reached1459.20QPS for the
monolith and552.05QPS for four shards on four CPUs, at the differing recalls
above. These small retained-cache results are not a production-capacity claim.

## Experimental result

`FrozenGlobalSearch` and the optional `FISSIONDB_EXPERIMENTAL_GLOBAL_ROUTE`
native API route once over normalized representative cosine scores, select the
global top probe budget, and execute those cells without a second routing scan.
Native plans have context-bound, query-bound, single-use tokens. Every live or
fission handle is rejected. Rerank is still per bank; only probes are global.

On a separate synthetic32k×64d frozen corpus whose four clusters were stored in
four banks, global64probes and uniform256probes returned exactly the same64
rankings and scores, at99.375% mean recall. The final bounded-heap implementation
measured1548.43QPS versus1002.86QPS at four callers:54.4% more throughput, with
p95latency3.411ms versus4.570ms. The monolith remained faster and slightly more
accurate:3143.91QPS,99.84375% recall. Global routing was slower on randomly
partitioned banks and did not consistently improve their recall.

The first experimental run was independently checked against float64 exhaustive
cosine and the union of representative scores:9,216 rows and3,072 route
selections passed. The final heap run preserved every result and route selection.
One small oracle boundary gap1.317×10⁻⁶ is retained and documented; no query was
removed or used to retune budgets. The final run peaked at164,360,192 bytes RSS
and223,047,680 bytes cgroup memory including cache, with no OOM or swap.

## Validation and evidence

The final experimental library passed20 tests. A library compiled without the
experimental flag passed12 ordinary group/console tests and skipped the7
experimental tests present at that point. An independent agent reviewed the
two-phase lifecycle, context leases and memory accounting; its performance
finding led to the bounded heap. Raw measurements, private index fixtures and
binaries remain in `work/production-scale-20261206/multiindex/`.

Selected JSON reports, protocols, audits, unit identities, test evidence and
small raw excerpts are preserved in
[multi-index-20261206](multi-index-20261206/manifest.json), with a SHA256 manifest.
No databases, vector files, native binaries or secrets are included in that
publication. The initial benchmark's ineffective `AllowedCPUs` property is
explicitly recorded; the subsequent CPU grid asserted actual affinity. A later
three-second compilation interval that overlapped the parent's separate113M
grid was reported to the parent for exclusion, and is preserved as an incident
note. It is not treated as a clean113M result here.

This qualification establishes neither113M/1B performance, multiple-NVMe
scaling, replica deployment, nor live global routing. The standard path retains
the live feature set; the global probe experiment is limited to immutable frozen
handles. No claim is made that independently built ANN indexes produce the same
candidates or answers as a rebuilt monolith.
