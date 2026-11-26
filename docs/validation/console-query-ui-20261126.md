# Console query form regression check — 2026-11-26

The query form now derives required inputs from both the search mode and the
vector source. TEXT disables the vector-source selector and hides both vector
inputs; switching back to VECTOR/HYBRID restores the appropriate requirements.
Multi-index results label cosine, BM25 and RRF scores explicitly. The pattern
dialog includes an optional HYBRID/category/date example with mapping-dependent
field names.

Validation used Node's `vm` with a minimal DOM and a stubbed API, without starting
the native engine or an HTTP server. JavaScript syntax and 13 focused assertions
passed: mode/source transitions, vector-free TEXT submission, HYBRID submission,
verbatim timestamp/int64 filter JSON, all score labels, legacy vector behavior
and the pattern example. [Archived output](console-query-ui-20261126.json).
This checks form behavior, not browser layout, HTTP integration or performance.
Only the front-end asset changed; no native build or benchmark was run.
