#ifndef FISSION_RESIDUAL_BONUS_INCLUDED
#define FISSION_RESIDUAL_BONUS_INCLUDED
/* Candidate expansion without expanding the suffix-page read set.
 * The primary heap alone defines the required pages. The larger prefix
 * reservoir supplies bonus assignments only if their whole secondary record
 * is covered by those pages. No IO occurs here. Keep both heaps independently
 * during the scan: selecting a prefix of a larger heap can change score ties.
 * The output array must not alias either input array.
 */
static int rc_bonus_page_cmp(const void*a,const void*b){
    uint64_t x=*(const uint64_t*)a,y=*(const uint64_t*)b;return (x>y)-(x<y);
}
static int rc_bonus_has_page(const uint64_t*pages,uint32_t count,uint64_t page){
    uint32_t low=0,high=count;
    while(low<high){uint32_t mid=low+(high-low)/2;if(pages[mid]<page)low=mid+1;else high=mid;}
    return low<count&&pages[low]==page;
}
static int rc_bonus_record_pages(const RcIndex*x,const PgCandidate*routes,uint32_t route_count,
                                 const RcCandidate*c,uint64_t pages[2],uint32_t*count){
    if(c->route>=route_count||routes[c->route].id>=x->m.K)return -1;
    const RcCell*cell=x->cells+routes[c->route].id;
    if(c->position>=cell->count||cell->suffix>x->m.suffix_bytes)return -1;
    uint64_t relative=(uint64_t)c->position*sizeof(RcSecondary);
    if(relative>x->m.suffix_bytes-cell->suffix)return -1;
    uint64_t at=cell->suffix+relative;
    if(sizeof(RcSecondary)>x->m.suffix_bytes-at)return -1;
    pages[0]=at/4096;pages[1]=(at+sizeof(RcSecondary)-1)/4096;
    *count=pages[0]==pages[1]?1:2;return 0;
}
static uint64_t rc_bonus_table_slots(uint32_t primary_count,uint32_t reservoir_count){
    uint64_t total=(uint64_t)primary_count+reservoir_count,slots=1;
    if(total>INT32_MAX)return 0;
    while(slots<2*total)slots*=2;
    return slots;
}
/* Scratch allocation estimate excludes caller-owned primary, reservoir/output.
 * Returns UINT64_MAX for unsupported sizes. It includes empty-table storage. */
uint64_t rc_bonus_scratch_bytes(uint32_t primary_count,uint32_t reservoir_count){
    uint64_t slots=rc_bonus_table_slots(primary_count,reservoir_count);
    if(!slots)return UINT64_MAX;
    uint64_t bytes=slots*8+(uint64_t)primary_count*16;
#if SIZE_MAX < UINT64_MAX
    if(bytes>SIZE_MAX)return UINT64_MAX;
#endif
    return bytes;
}
/* Insert record identity into an open-addressed table. UINT64_MAX cannot be a
 * valid key: record positions are smaller than the per-cell uint32 count. */
static int rc_bonus_first(uint64_t*seen,uint64_t slots,const RcCandidate*c){
    uint64_t key=((uint64_t)c->route<<32)|c->position,at=mix(key)&(slots-1);
    while(seen[at]!=UINT64_MAX){if(seen[at]==key)return 0;at=(at+1)&(slots-1);}
    seen[at]=key;return 1;
}

int rc_add_page_bonus(const RcIndex*x,const PgCandidate*routes,uint32_t route_count,
                      const RcCandidate*primary,uint32_t primary_count,
                      const RcCandidate*reservoir,uint32_t reservoir_count,
                      RcCandidate*output,uint32_t capacity){
    if(!x||!x->cells||!routes||!route_count||(!primary&&primary_count)||
       (!reservoir&&reservoir_count)||(!output&&capacity)||capacity<primary_count)return -1;
    uint64_t slots=rc_bonus_table_slots(primary_count,reservoir_count);
    if(!slots||rc_bonus_scratch_bytes(primary_count,reservoir_count)==UINT64_MAX)return -1;
    if(!primary_count)return 0;
    uint64_t*pages=malloc((size_t)primary_count*16),*seen=malloc((size_t)slots*8);
    if(!pages||!seen){free(pages);free(seen);return -2;}
    memset(seen,255,(size_t)slots*8);uint32_t pn=0,used=0;int result=-1;
    for(uint32_t i=0;i<primary_count;i++){
        uint64_t required[2];uint32_t n=0;
        if(rc_bonus_record_pages(x,routes,route_count,primary+i,required,&n))goto done;
        for(uint32_t j=0;j<n;j++)pages[pn++]=required[j];
        if(rc_bonus_first(seen,slots,primary+i))output[used++]=primary[i];
    }
    qsort(pages,pn,sizeof(*pages),rc_bonus_page_cmp);uint32_t distinct=0;
    for(uint32_t i=0;i<pn;i++)if(!distinct||pages[i]!=pages[distinct-1])pages[distinct++]=pages[i];
    for(uint32_t i=0;i<reservoir_count;i++){
        uint64_t required[2];uint32_t n=0;
        if(rc_bonus_record_pages(x,routes,route_count,reservoir+i,required,&n))goto done;
        if(!rc_bonus_has_page(pages,distinct,required[0])||
           (n==2&&!rc_bonus_has_page(pages,distinct,required[1])))continue;
        if(!rc_bonus_first(seen,slots,reservoir+i))continue;
        if(used==capacity){result=-3;goto done;}
        output[used++]=reservoir[i];
    }
    qsort(output,used,sizeof(*output),rc_visit_cmp);result=(int)used;
done:free(pages);free(seen);return result;
}
#endif
