# Console workspace validation — 2026-11-26

The local console now exposes Mappings, Console DSL and Discover in its sidebar
and links from index details. The engine's vector/scoring paths are unchanged.

## Automated checks

* 140 Python tests passed in 15.39 seconds, with no skips: `test_mapping.py`,
  `test_query_language.py`, `test_query_filter.py`, `test_console.py`,
  `test_console_discover.py`, `test_console_patterns.py`.
* 32 workspace controller assertions and 40 Discover precision/operator
  assertions passed in Node. The CI now runs both standalone CommonJS tests.
* JavaScript syntax and `git diff --check` passed.

The tests cover real small native collections, unloaded schema inspection,
legacy browsing, exact signed int64 and timestamps, AND intersections, canonical
DSL handoff, cursor validation, page/response limits, SQLite work interruption,
nonblocking admission and lease cleanup. UI unit tests exercise controllers and
exact literals; browser layout is checked separately below.

## Browser checks

A separate console on port 8091 used two synthetic 64d collections with 65 rows
each. No benchmark index was copied or loaded for this test.

* Both mappings and their shared typed fields appeared in the Mappings page.
* A clicked category and a date range selected the expected eight documents.
* A clicked and edited int64 filter retained `9007199254741017`, then returned
  the same two document-24 hits through the BM25 DSL console.
* Repeating a category in the DSL and a chip produced a canonical intersection;
  the generated search executed and returned eight hits.
* Navigation retained query text, parameters and the last successful response.
* A result link opened document 21 directly, including its exact metadata and
  stored text. Pagination advanced from 50 to the remaining 15 rows in one index.
* Main Discover controls and values are 12–13 px; legacy tags are labelled as
  untyped rather than claiming a declared mapping.

These tiny-fixture timings are functional checks, not latency benchmarks.

## Live deployment

The existing user service `fissiondb-console.service` was restarted on port 8090
from this checkout, with its existing catalog and roots. API checks confirmed
identical index IDs, names, paths, document counts and dimensions before/after:

| Index | Dimensions | Allocated documents | State |
|---|---:|---:|---|
| Playground | 128 | 8,192 | Loaded |
| Qdrant · 10M | 768 | 10,150,000 | Unloaded |

All six UI assets matched the checkout. Mapping inspection worked for the
unloaded 10M index without loading it. Its mapping is correctly reported absent.
Discover selected the already-loaded Playground, displayed its existing tags,
and a click on `topic = "science"` filtered its real document page. No collection
was converted or deleted, and no heavy benchmark or external transfer was run.

Local evidence: `work/release-20261126/discover-qa/` contains the before/after
inventories, backend/JS test logs and `front-live.png` screenshot. These runtime
artifacts are intentionally not part of the source release.
