# Deferred prepared generations (experimental)

Compile with `FISSIONDB_EXPERIMENTAL_DEFERRED_GENERATION`. This is an opt-in,
local, two-bank prototype. The ordinary build and journal/checkpoint formats
remain unchanged. A build without this macro has the exact SHA-256 of the
previous frozen-routing/filter-mask library when compiled with the same flags.

A permanent writer exports a coherent, already indexed live state into a
**closed inactive bank**. Another bank continues serving searches. After the
new bank is opened and its generation statistics verified, the caller can
switch readers between queries and close the previous bank. Only then may
that previous bank be reused. No published bank can be mutated through the
experimental native API. An idempotency lookup of an existing receipt may still
return its existing ID without writing.

The immutable vector base and residual index are reused by the caller.
`base-tags.bin` is hard-linked, after validating identity, from the immutable
source. Therefore this first prototype requires the same filesystem for that
file. It is not a network replica or a general snapshot format.

## Native APIs

```c
int anchor_index_experimental_publish_generation(
    AnchorIndex *writer, const char *bank_directory,
    uint64_t generation, uint64_t out[24]);
int anchor_index_experimental_generation_stats(
    AnchorIndex *index, uint64_t out[12]);
```

The bank directory must exist. `generation` must be positive and greater than
the previously sealed number in that bank. The caller waits for Fission split
drain before export. A concurrent new split can cause `-4`, in which case no
pending marker is created; retry only after draining. Other failures return
`-1`. The writer must remain alive while the export call runs.

Export acquires `writer_mutex`, then the split-job/publication locks and the
live read lock. This prevents source compaction, append and arena reuse while
the captured checkpoint and payload are copied. Source data is never modified.
The inactive bank's `live.lock` and `live.log` must both be exclusively lockable.
Mutable aliases, symlinks, hard links and the source directory itself are
rejected. The bank's old seal, identities and journal/code/state checksums are
verified before changing a previously published file.

The journal prefix is reused only when source identity and header match the
previous seal; its checksum is verified by reading the bank prefix. The new
tail alone is copied. A source compaction or header-version transition forces
a full journal refresh and is explicitly counted. The **entire** code arena is
read and compared in 1 MiB chunks; only different chunks are written. This is
incremental copying, not an incremental dirty-block lookup. The bank's complete
prepared topology is written with new log/code inode bindings and a recomputed
checksum. Code comparison reads both the source and bank; old-bank checksum
verification adds another old-code pass.

`generation.pending` is persisted before mutation of any sealed payload.
After payload/config/checkpoint fsync, a checksummed `generation.seal` is
renamed and the directory fsynced, then the pending marker is removed and that
removal fsynced. Readers reject a pending bank. An interrupted bank is retained
for diagnosis and must not be retried in place; use a new bank after preserving
it. An external durable `CURRENT` pointer and reader switchover belong to the
runner, not this native API.

Export counters, by array index:

| Index | Meaning |
|---:|---|
| 0–4 | Generation, total allocated count, journal end, deleted count, request receipts |
| 5–7 | Journal prefix reused, journal bytes copied, prior journal bytes read for verification |
| 8–10 | Source code bytes read, bank code bytes read (verification plus comparison), code bytes written |
| 11–12 | Prepared state bytes written, immutable base-tags bytes shared |
| 13–14 | Whole export nanoseconds, writer mutex held nanoseconds |
| 15–16 | Fission cells, Fission records |
| 17 | Full-copy reason flags: 1=new bank, 2=source log inode changed, 4=header changed |
| 18–19 | Code arena bytes, Fission chunks |
| 20–23 | XXH64 journal/code/state digests, seal byte size |

## Reader contract and limitations

The presence of a valid seal activates read-only generation behavior. A caller
must require the seal and verify the statistics **before serving**; a directory
without a seal remains an ordinary mutable live directory for compatibility.
The reader validates the complete journal, code arena and prepared-state
checksums. It must load exactly that Fission checkpoint at the sealed journal
end: silent fallback rebuild and tail rerouting are forbidden. No split worker
is started, and closing the reader does not checkpoint or change sealed files.

The reader still replays the **whole logical journal** to reconstruct metadata,
deletions, receipts and the derived `live.rows` file. This is not incremental
logical-state restoration. Its cost and full reader opening time must be
measured separately from query latency. The export can save data copying and
Fission rebuilding while opening cost still grows with the journal. Compaction,
code scanning and full verification likewise are not constant-time. No claim
of sustained throughput, 15-minute freshness or billion-vector capacity follows
from this implementation alone.

Reader statistics indices:

| Index | Meaning |
|---:|---|
| 0–2 | Read-only generation flag, generation number, prepared checkpoint loads |
| 3–4 | Fission records rerouted during recovery, Fission rebuild calls |
| 5–7 | Logical journal records replayed, bytes replayed, replay-loop nanoseconds |
| 8–11 | Total allocated count, journal end, deleted count, receipt count |

An accepted reader must have indices 0=1, 2=1, 3=0, 4=0. Logical replay time
includes record processing and derived row writes, but excludes final row fsync
and other opening work; the runner's open-wall timer includes those costs.

## Correctness tests

`tests/test_deferred_generation.py` covers two-bank incremental catch-up,
bit-identical IDs/scores/snapshot counters, stable old readers during writer
mutation, category/date metadata, deletes, idempotency, native mutation refusal,
aliases, prepared-state corruption, compaction refresh, immutable base tags,
six failure-return stages, and a real SIGKILL after a durable pending marker.
The SIGKILL test keeps the previous reader open, verifies it remains usable,
refuses the interrupted bank, and recovers acknowledged writer records.

Test-only `FISSIONDB_TEST_GENERATION_FAILURES` enables failure/stop hooks. They
are absent from benchmark and production builds. Those small synthetic tests
do not establish a 113M performance result.
