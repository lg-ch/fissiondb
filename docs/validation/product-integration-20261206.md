# Standard product integration — 2026-12-06

The root product binaries were rebuilt from the current source with default
Makefile flags. The console and native multi-index group now work with the
ordinary library, without selecting a private experimental `.so`.

Before rebuilding, all eleven root binaries were copied and SHA256-verified in
`work/production-scale-20261206/product-before-build/`. The build used
`make -B -j2 product`, without experimental macros. SQLite development headers
were absent on this host. The referenced Ubuntu package returned404, so the
official SQLite3.45.1 source archive supplied only `sqlite3.h` and `sqlite3ext.h`
in the private build directory. No system package or SQLite runtime was changed;
the existing documented `libsqlite3-dev` dependency remains required for source
builds. The unsuccessful first build log is preserved.

Default library loading was verified with `FISSIONDB_ANCHOR_LIBRARY` unset:
`anchor_query_snapshot` is available and the experimental global-route ABI is
absent. The native/HTTP/console test selection completed with **409 passed and
8 skipped** in100.69seconds. The eight skips are the explicitly experimental
global-route tests. Coverage includes CRUD, idempotency, exact ordered fields,
frozen base tags, live fission/splits/concurrency, recovery, residual dimensions,
pattern mapping and fail-closed multi-index behavior.

An isolated ARM64 wheel was built and installed locally without fetching Python
dependencies. A smoke process launched from `/tmp`, with no native override,
loaded the library inside that wheel rather than the repository's root binary.
It checked namespaced IDs, pattern search, exact timestamps beyond2⁵³, int64max,
vector/metadata replacement, appends after query-context creation, append/delete
idempotency, empty filters and reopen. All ten console HTML/JS/CSS assets were
present. The wheel remains a local build artifact; it was not uploaded to a
package registry.

Evidence is recorded in
`work/production-scale-20261206/product-integration/` and selected into
[product-integration-20261206/manifest.json](product-integration-20261206/manifest.json).
The experimental frozen global-routing benchmark remains a separate opt-in
qualification; no experimental path became the console's default. No throughput
claim is derived from these overlapping build and correctness-test activities.

After the final optional sidecar hooks were frozen, the standard product was
rebuilt again with the same default flags and private SQLite headers. All eleven
binary SHA256 values are identical to the binaries covered by the 409 passing
tests above. The 44 shipped Python and UI source files also match the installed
wheel. The source manifest remained unchanged during this final rebuild, so no
duplicate test campaign was needed. Original binaries were backed up before
replacement; benchmark snapshots were not modified. The final comparison is in
[product-final-build-20261206/report.json](product-final-build-20261206/report.json).

The subsequent a7 sidecar changes are also disabled by default. A fresh standard
rebuild after that candidate was frozen again produced eleven identical binary
SHA256 values, with the same 44 Python/UI files as the tested wheel:
[product-final-a7-build-20261206/report.json](product-final-a7-build-20261206/report.json).
