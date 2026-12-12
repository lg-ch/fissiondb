/* Decoded postings are immutable, owned by exactly one BaseTags instance.
 * Reader pins are independent of the live rwlock: several readers may hold it.
 */
typedef struct FilterPostingEntry {
    struct FilterPostingEntry *previous,*next;
    uint64_t offset,size,checksum,owned,pins;
    roaring_bitmap_t *bitmap;
} FilterPostingEntry;
typedef struct {
    pthread_mutex_t mutex;
    int initialized;
    struct stat identity;
    uint64_t budget,owned;
    FilterPostingEntry *first,*last;
} FilterPostingCache;
