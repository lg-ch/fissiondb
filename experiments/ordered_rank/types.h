#include "format.h"
#include <sys/mman.h>
#ifdef FISSIONDB_EXPERIMENTAL_ORDERED_RANK_PARALLEL
#include <omp.h>
#endif
typedef struct {
    int fd;
#ifdef FISSIONDB_EXPERIMENTAL_ORDERED_RANK_PARALLEL
    int threads;
#endif
    struct stat identity, source_identity;
    void *mapping;
    uint64_t bytes, verify_ns;
    const OrderedRankHeader *header;
    const uint64_t *dictionary, *checksums, *data;
} OrderedRank;
