/* Experimental, local immutable ID sidecar. Public ABI remains unchanged. */
/* Frozen before a7 qualification. Only gaps within one original aligned cell
 * read are coalesced; never join two cells or unrelated source regions. */
#define FR_COALESCE_GAP_BYTES ((size_t)16384)
static size_t fr_selected_span_end(const uint8_t*pages,size_t total,size_t begin){
    if(begin>=total||!pages[begin])return begin;
    size_t end=begin;
    while(end<total&&pages[end])end++;
    while(end<total){
        size_t next=end;
        while(next<total&&!pages[next]&&next-end<=FR_COALESCE_GAP_BYTES/4096)next++;
        if(next==total||next-end>FR_COALESCE_GAP_BYTES/4096)break;
        end=next;
        while(end<total&&pages[end])end++;
    }
    return end;
}
typedef struct {
    uint64_t header[512];
    uint64_t *page_hashes;
    struct stat identity, sidecar_identity;
    int fd, direct_fd;
} FilteredResidualIndex;
typedef struct {
    /* ids owns both its capacity-byte ID prefix and a trailing uint32 array
       of eligible record positions. One allocation preserves all existing
       cleanup paths. stats[0] includes this trailing array and page flags. */
    uint8_t *ids, *pages;
    size_t capacity, page_capacity;
    int enabled;
    /* owned scratch, queries, fallbacks, ID requests/bytes/entries,
       code requests/requested bytes, code pages read/skipped, integrity failures.
       Read pages include coalesced gaps; skipped pages were not requested. */
    uint64_t stats[11];
    uint64_t candidate_signature[4]; /* routed/heap XXH64, heap count, probes */
} FilteredResidualQuery;
