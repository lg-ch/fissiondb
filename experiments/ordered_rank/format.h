#ifndef FISSION_ORDERED_RANK_FORMAT_H
#define FISSION_ORDERED_RANK_FORMAT_H
#include <stdint.h>
/* All integers little-endian. Rank0 is missing, ranks1..dictionary_count map
 * to strictly increasing canonical sortable uint64 values. Each data block
 * covers65536 IDs and contains presence[1024], then rank bit0[1024], bit1,...
 * Padding bits past base_n are zero in every plane. No packed C structs. */
#define ORDERED_RANK_MAGIC "FISORD01"
#define ORDERED_RANK_VERSION UINT64_C(1)
#define ORDERED_RANK_HEADER_BYTES UINT64_C(512)
#define ORDERED_RANK_BLOCK_SHIFT UINT64_C(16)
#define ORDERED_RANK_WORDS UINT64_C(1024)
#define ORDERED_RANK_PLANE_BYTES UINT64_C(8192)
typedef struct {
    char magic[8];
    uint64_t version, header_bytes, base_n, fingerprint;
    uint64_t source_header_hash, source_index_hash, source_file_bytes;
    uint64_t dictionary_count, rank_bits, block_shift, block_count, block_bytes;
    uint64_t dictionary_offset, dictionary_bytes, checksums_offset, checksums_bytes;
    uint64_t data_offset, data_bytes, file_bytes;
    uint64_t dictionary_hash, checksums_hash, header_hash, present_count, reserved0;
    char field[128];
    char kind[16];
    uint64_t reserved[21];
} OrderedRankHeader;
_Static_assert(sizeof(OrderedRankHeader)==512,"ordered rank header layout");
/* dictionary_offset=512, dictionary_bytes=D*8.
 * checksums_offset=dictionary_offset+dictionary_bytes, bytes=block_count*8.
 * data_offset=round_up(checksums_offset+checksums_bytes,4096); gap is zero.
 * block_bytes=(rank_bits+1)*8192; data_bytes=block_count*block_bytes.
 * file_bytes=data_offset+data_bytes; no trailing bytes.
 * rank_bits=ceil(log2(D+1)), with D>=1 and bits<=32.
 * Hashes: XXH64(seed0), dictionary raw bytes; checksum table raw bytes;
 * each checksum[i] hashes exactly data block i (including zero tailpadding).
 * Header hash covers all512 bytes with header_hash set to zero.
 * field is a nonempty canonical ASCII name [A-Za-z_][A-Za-z0-9_-]*,
 * kind is int64, timestamp or float64; unused bytes and reserved fields zero.
 * Builder MUST verify leaf disjointness, presence, source payload checksums,
 * every canonical prefix equivalence and source identity stability. Source
 * binding hashes refer to the unchanged FISBTG01 header/index, not queries.
 */
#endif
