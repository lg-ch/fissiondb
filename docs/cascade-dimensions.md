# Cascade dimensions and persisted encoding

The immutable cascade and its live hybrid overlay accept vectors of width
1–1024. Routing representatives occupy **one int8 byte per original dimension**
in RAM. The exact float16 vectors likewise use the original width. Rotation uses
`D = max(8, next_power_of_two(input_dimension))` for indexes built by the standard
builder; zero padding belongs only to that transform, not to the stored centers
or exact vectors. Conversion rejects a source whose padded representative
coordinates are nonzero, rather than silently changing its routing geometry.

Conversion preserves the source residual coefficients and quantization. It does
not substitute a shorter TQ1 code for a low-dimensional TQ4 code:

| Transform width D | Quantization per coordinate | Residual coordinates | Encoded payload bits |
| --- | ---: | ---: | ---: |
| 8, 16, 32, 64 | 4 | D | 32, 64, 128, 256 |
| 128 | 4 | 128 | 512 |
| 256 | 2 | 256 | 512 |
| 512 | 1 | 512 | 512 |
| 1024 | 1 | 512 | 512 |

Thus 768d uses the 1024-wide transform and a 512-bit residual, while its routing
center is 768 bytes and its exact vector is 1536 bytes. This retains the existing
768d production encoding. It does not claim that padding or dimension alone
predicts retrieval quality.

A standard cascade uses `min(256, payload_bits)` prefix bits. Both beta and gain
are stored with the prefix; document identity, exact-vector offset and remaining
encoded bits are stored with the suffix. Record bytes across the two files are
`20 + payload_bits / 8`, before per-cell 4096-byte alignment and checksums. Even
when the entire code fits in the prefix, the suffix still carries identity and
exact-vector offset. The 512-bit format also supports the previous 128-, 384-
and 512-bit prefix experiments. All reads retain the existing bounded O_DIRECT
pipeline and contiguous cell slots.

When probes are omitted, the adapter selects
`min(number_of_cells, max(64, ceil(1.5 * input_dimension / 64) * 64))`:
1536 at 1024d and 1152 at 768d, when enough cells exist. An explicit probe budget
overrides this default. This is a deterministic starting configuration, **not a
recall guarantee**. Recall and latency need validation on representative query
panels and geometries. An empty base is valid and is intended for an initially
empty live overlay; its search performs no code or rerank reads.

## Compatibility

The 96-byte header remains twelve little-endian uint64 words. The original
1024d files retain their version field (the prefix-bit count alone) and their
exact record layout. A generalized format stores
`version = (2 << 32) | (payload_bits << 16) | prefix_bits`; `input` and `D` retain
their original header positions. Opening rejects a library built for another
encoded width. Checksums and metadata column bindings cover the new header.
Existing indexes are never implicitly rewritten on open.

The overlay stores exactly `2 * input_dimension` bytes per normalized float16
vector and persists that width in its limits. Reopening with another dimension
is rejected. The old 1024d C helper ABI remains available; new dimension-aware
helpers are used by the adapter. All query sessions share the same immutable
native-width representatives and use independent query buffers.

## Validation scope

`test_static_dimensions.py` compares the cascade with the production residual
reader at 19 widths, including non-powers of two, TQ4/TQ2/TQ1 boundaries, 768d
and 1024d. With an untruncated prefix pool, returned IDs and scores match at
widths above one. At width one, normalization creates only two possible vector
values; exact score ties can select different equivalent IDs because the old
residual heap and cascade use different tie selection. Scores remain identical.

The suite also covers empty bases, shared sessions after parent close,
category/date sidecars, publication of inserted/replaced/deleted vectors,
pending-operation recovery, and categorical EXISTS on an empty base whose
category dictionary has not yet seen any values. These are small correctness
fixtures, not new large-corpus recall or latency measurements. The existing
1024d static and shared-session regression fixtures are retained.
