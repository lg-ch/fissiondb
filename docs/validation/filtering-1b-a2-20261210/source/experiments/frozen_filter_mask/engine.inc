/* Exact, per-query frozen eligibility. This temporary mask never replaces the
 * original allowed bitmap: live replacement vectors and snapshot cardinality
 * still need those IDs. Build and reads run under the existing live read lock.
 * It is rebuilt on every eligible query, never persisted or shared by contexts.
 */
#include "bitmap.inc"
static uint64_t frozen_filter_now_ns(void){
    struct timespec ts;clock_gettime(CLOCK_MONOTONIC,&ts);
    return (uint64_t)ts.tv_sec*UINT64_C(1000000000)+(uint64_t)ts.tv_nsec;
}
/* Optional allocation follows ANC_ALLOC accounting, but budget/allocation
 * failure retains the original Roaring path rather than failing the context.
 * Preserve room for both normal 8 MiB IO buffers, or the largest frozen cell
 * if larger, so the optional mask cannot introduce a new IO-budget failure.
 */
static void frozen_filter_allocate(AnchorQuery*c,uint64_t*owned,uint64_t memory){
    const AnchorIndex*idx=c->index;
    if(idx->residual_fd<0||idx->meta.n<=0)return;
    uint64_t words=((uint64_t)idx->meta.n+63)/64,bytes=words*sizeof(uint64_t);
    c->frozen_filter_stats[8]=bytes;
    if(words>SIZE_MAX/sizeof(uint64_t))return;
    uint64_t largest=8u*1024*1024;
    int entry=4+idx->meta.cdim*idx->meta.tqbits/8;
    for(int k=0;k<idx->meta.K;k++){
        uint64_t off=idx->offs[k]/entry*72;
        uint64_t size=(idx->offs[k+1]-idx->offs[k])/entry*72;
        if(size)size=(size+(off&4095)+4095)&~UINT64_C(4095);
        if(size>INT_MAX)return;
        if(size>largest)largest=size;
    }
    if(memory&&(*owned>memory||bytes>memory-*owned||2*largest>memory-*owned-bytes))return;
    c->frozen_filter_mask=calloc((size_t)words,sizeof(uint64_t));
    if(!c->frozen_filter_mask)return;
    c->frozen_filter_words=(size_t)words;c->frozen_filter_stats[0]=bytes;*owned+=bytes;
}
static void frozen_filter_prepare(AnchorQuery*c){
    c->frozen_filter_active=0;c->frozen_filter_stats[7]=0;
    if(!c->allowed){c->frozen_filter_stats[3]++;return;}
    if(!c->frozen_filter_mask){c->frozen_filter_stats[2]++;return;}
    uint64_t started=frozen_filter_now_ns(),containers=0;
    uint64_t selected=frozen_filter_export(c->frozen_filter_mask,(uint64_t)c->index->meta.n,
                                          c->allowed,&containers);
    uint64_t exported=frozen_filter_now_ns();
    c->filter_profile.values[15]=exported-started;c->filter_profile.values[19]=containers;
    if(selected==UINT64_MAX){c->frozen_filter_stats[2]++;return;}
    c->filter_profile.values[17]=selected;
    /* Tombstones were already removed from allowed. Enumerate only replacement
     * vectors here; metadata-only replacements retain their frozen vectors. */
    uint64_t removed=anchor_live_clear_overridden_bits(c->index->live,c->frozen_filter_mask,
                                                       (uint64_t)c->index->meta.n);
    c->filter_profile.values[16]=frozen_filter_now_ns()-exported;
    c->filter_profile.values[18]=removed;selected-=removed;
    c->frozen_filter_stats[1]++;c->frozen_filter_stats[6]+=frozen_filter_now_ns()-started;
    c->frozen_filter_stats[7]=selected;c->frozen_filter_active=1;
}
/* Quiescent-context diagnostic, cumulative except last_selected. No ABI change
 * to normal builds. Fields: owned bytes, dense queries, memory-fallback queries,
 * unfiltered queries, dense/original membership checks, build ns,
 * last selected frozen IDs, required bytes. Counts exclude small exact filters.
 */
int anchor_query_experimental_frozen_filter_stats(AnchorQuery*c,uint64_t out[9]){
    if(!c||!out)return -1;memcpy(out,c->frozen_filter_stats,sizeof(c->frozen_filter_stats));return 0;
}
/* Version 1, last query only, integer nanoseconds/bytes/counts. Not cumulative.
 * Invalid/failed contexts are rejected; output is not written on failure. */
int anchor_query_experimental_filter_profile(AnchorQuery*c,uint64_t out[20]){
    if(!c||!out||c->failed||!c->snapshot_valid||c->filter_profile.values[0]!=1)return -1;
    memcpy(out,c->filter_profile.values,sizeof(c->filter_profile.values));return 0;
}
