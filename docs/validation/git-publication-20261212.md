# Git publication verification — 12 December 2026

The code and selected benchmark evidence were pushed to
`origin/codex/release-integration` at
`a96e42276a388de53f732a5f56677e1d3ab69619`. The remote ref matched the local
commit after the push. Private `work/` state, corpus files, newly built native
libraries and credentials were excluded.

The publication adds a build helper for the optional filter variants, promotes
the metadata builder and journal auditor into `scripts/`, and removes private
benchmark-library dependencies from the new filter and HTTP tests. The native
kernels used by the recorded billion-vector measurements were not changed.

Validation:

- `make -j4 product` passed.
- 55 targeted tests passed using native variants compiled from current sources.
- The complete Python suite reported 1,010 passed, 18 skipped and two setup
  errors in 225.30 seconds. Both errors were missing SQLite development headers
  while compiling the small-cap BM25 test library.
- After setting `FISSIONDB_SQLITE_INCLUDE` to the existing SQLite 3.45.1 headers,
  whose hashes match the [published dependency manifest](product-integration-20261206/dependencies/manifest.json),
  both affected tests passed in 0.36 seconds. No engine or test code was changed
  for this retry. Thus 1,012 distinct Python tests passed across the full run and
  focused retry; the initial errors remain in the evidence.
- All three Node console suites passed: workspace, Discover and vector operations.
- The source archive includes the optional kernels, build helper and promoted
  scripts, and excludes private `work/` files.
- A credential-pattern scan found no matches in the staged files or the
  unpublished Git-history blobs. Selected documentation was separately audited.

The [manifest and logs](git-publication-20261212/manifest.json) preserve the
initial test failures and successful retry. These are local build/correctness
checks, not a new performance benchmark or a claim that remote CI has finished.
