/* Read-only conversion of valid Roaring containers. Dense containers are copied
 * as words, runs filled as ranges, and only array containers enumerate values.
 * Shared/COW containers are unwrapped without modifying or freeing their owner.
 * The destination is bounded by ceil(base_n/64), including its partial word. */
#include <roaring/containers/containers.h>
static void frozen_filter_set_range(uint64_t*bits,uint32_t first,uint32_t end){
    if(first>=end)return;
    uint32_t a=first>>6,z=(end-1)>>6;
    uint64_t low=UINT64_MAX<<(first&63);
    uint64_t high=UINT64_MAX>>(63-((end-1)&63));
    if(a==z){bits[a]|=low&high;return;}
    bits[a]|=low;
    if(z>a+1)memset(bits+a+1,255,(size_t)(z-a-1)*sizeof(*bits));
    bits[z]|=high;
}
static uint64_t frozen_filter_export(uint64_t*bits,uint64_t base_n,
                                    const roaring_bitmap_t*allowed,uint64_t*visited){
    const roaring_array_t*a=&allowed->high_low_container;
    uint64_t selected=0;*visited=0;
    memset(bits,0,(size_t)((base_n+63)/64)*sizeof(*bits));
    for(int32_t i=0;i<a->size;i++){
        uint64_t base=(uint64_t)a->keys[i]<<16;
        if(base>=base_n)break;
        uint32_t limit=base_n-base<65536?(uint32_t)(base_n-base):65536;
        uint64_t*dst=bits+(base>>6);uint8_t type=a->typecodes[i];
        const void*container=container_unwrap_shared(a->containers[i],&type);
        (*visited)++;
        if(type==BITSET_CONTAINER_TYPE_CODE){
            const bitset_container_t*b=container;size_t words=(limit+63u)/64u;
            memcpy(dst,b->array,words*sizeof(*dst));
            if(limit&63)dst[words-1]&=(UINT64_C(1)<<(limit&63))-1;
            if(limit==65536&&b->cardinality>=0)selected+=(uint32_t)b->cardinality;
            else for(size_t w=0;w<words;w++)selected+=(uint64_t)__builtin_popcountll(dst[w]);
        }else if(type==ARRAY_CONTAINER_TYPE_CODE){
            const array_container_t*b=container;
            for(int32_t j=0;j<b->cardinality&&b->array[j]<limit;j++){
                uint32_t id=b->array[j];dst[id>>6]|=UINT64_C(1)<<(id&63);selected++;
            }
        }else if(type==RUN_CONTAINER_TYPE_CODE){
            const run_container_t*b=container;
            for(int32_t j=0;j<b->n_runs;j++){
                uint32_t first=b->runs[j].value,end=first+(uint32_t)b->runs[j].length+1;
                if(first>=limit)break;if(end>limit)end=limit;
                frozen_filter_set_range(dst,first,end);selected+=end-first;
            }
        }else return UINT64_MAX; /* Unknown representation: original membership fallback. */
    }
    return selected;
}
