/* An immutable, verified ordered-rank map. Current live tags are deliberately
 * applied by the original caller after the accelerated base group. */
static int ordered_rank_same_stat(const struct stat *a, const struct stat *b) {
    return a->st_dev==b->st_dev && a->st_ino==b->st_ino && a->st_size==b->st_size &&
        a->st_mtim.tv_sec==b->st_mtim.tv_sec && a->st_mtim.tv_nsec==b->st_mtim.tv_nsec &&
        a->st_ctim.tv_sec==b->st_ctim.tv_sec && a->st_ctim.tv_nsec==b->st_ctim.tv_nsec;
}
static void ordered_rank_destroy(OrderedRank *r) {
    if (!r) return;
    if (r->mapping && r->mapping!=MAP_FAILED) munmap(r->mapping,(size_t)r->bytes);
    if (r->fd>=0) close(r->fd);
    free(r);
}
static void ordered_rank_clear(BaseTags *b) {
    ordered_rank_destroy(b->ordered_rank); b->ordered_rank=NULL;
}
static int ordered_rank_name(const char *text, size_t capacity) {
    size_t n=strnlen(text,capacity);
    if (!n || n==capacity || !((text[0]>='A'&&text[0]<='Z') ||
        (text[0]>='a'&&text[0]<='z') || text[0]=='_')) return 0;
    for (size_t i=1;i<n;i++) if (!((text[i]>='A'&&text[i]<='Z') ||
        (text[i]>='a'&&text[i]<='z') || (text[i]>='0'&&text[i]<='9') || text[i]=='_' || text[i]=='-')) return 0;
    for (size_t i=n+1;i<capacity;i++) if (text[i]) return 0;
    return 1;
}
/* Return rank < bound for one word, intersected with presence. */
static uint64_t ordered_rank_less(const uint64_t *block, unsigned bits, int word, uint64_t bound) {
    uint64_t present=block[word];
    if (!bound) return 0;
    if (bound >= (UINT64_C(1)<<bits)) return present;
    uint64_t less=0, equal=present;
    for (unsigned b=bits;b-->0;) {
        uint64_t plane=block[(b+1)*1024+word];
        if ((bound>>b)&1) { less|=equal&~plane; equal&=plane; }
        else equal&=~plane;
    }
    return less;
}
/* Branch on each bound bit once per8192-byte plane, then let the compiler
 * vectorize the straight word operations. Both bounds share each input plane. */
static void ordered_rank_range(const uint64_t *block,unsigned bits,uint64_t count,
                               uint64_t low,uint64_t high,uint64_t out[1024]) {
    uint64_t less_low[1024]={0},less_high[1024]={0},equal_low[1024],equal_high[1024];
    int use_low=low>1,use_high=high<=count;
    memcpy(equal_low,block,8192);memcpy(equal_high,block,8192);
    if(!use_high)memcpy(less_high,block,8192);
    for(unsigned b=bits;b-->0;){
        const uint64_t *plane=block+(b+1)*1024;
        int lb=(int)((low>>b)&1),hb=(int)((high>>b)&1);
        if(use_low&&use_high){
            if(lb&&hb)for(int w=0;w<1024;w++){uint64_t v=plane[w];less_low[w]|=equal_low[w]&~v;equal_low[w]&=v;less_high[w]|=equal_high[w]&~v;equal_high[w]&=v;}
            else if(lb)for(int w=0;w<1024;w++){uint64_t v=plane[w];less_low[w]|=equal_low[w]&~v;equal_low[w]&=v;equal_high[w]&=~v;}
            else if(hb)for(int w=0;w<1024;w++){uint64_t v=plane[w];equal_low[w]&=~v;less_high[w]|=equal_high[w]&~v;equal_high[w]&=v;}
            else for(int w=0;w<1024;w++){uint64_t v=plane[w];equal_low[w]&=~v;equal_high[w]&=~v;}
        }else if(use_low){
            if(lb)for(int w=0;w<1024;w++){uint64_t v=plane[w];less_low[w]|=equal_low[w]&~v;equal_low[w]&=v;}
            else for(int w=0;w<1024;w++)equal_low[w]&=~plane[w];
        }else if(use_high){
            if(hb)for(int w=0;w<1024;w++){uint64_t v=plane[w];less_high[w]|=equal_high[w]&~v;equal_high[w]&=v;}
            else for(int w=0;w<1024;w++)equal_high[w]&=~plane[w];
        }
    }
    for(int w=0;w<1024;w++)out[w]=less_high[w]&~less_low[w];
}
int anchor_live_ordered_rank_configure(AnchorLive *l, const char *path, uint64_t limit) {
    if (!l || !l->base_tags) return -1;
    pthread_rwlock_wrlock(&l->lock);
    OrderedRank *r=NULL; int rc=-1;
    if (!path) { ordered_rank_clear(l->base_tags); rc=0; goto done; }
    struct timespec begin,end; clock_gettime(CLOCK_MONOTONIC,&begin);
    r=calloc(1,sizeof(*r)); if (!r) goto done;
    r->fd=-1;
#ifdef FISSIONDB_EXPERIMENTAL_ORDERED_RANK_PARALLEL
    r->threads=1;
#endif
    r->fd=open(path,O_RDONLY|O_NOFOLLOW);
    if (r->fd<0 || fstat(r->fd,&r->identity) || !S_ISREG(r->identity.st_mode) ||
        r->identity.st_size<512 || (uint64_t)r->identity.st_size>limit ||
        (uint64_t)r->identity.st_size>SIZE_MAX || fstat(l->base_tags->fd,&r->source_identity)) goto done;
#ifdef FISSIONDB_EXPERIMENTAL_FILTER_POSTING_CACHE
    if (!ordered_rank_same_stat(&r->source_identity,&l->base_tags->cache.identity)) goto done;
#endif
    r->bytes=(uint64_t)r->identity.st_size;
    r->mapping=mmap(NULL,(size_t)r->bytes,PROT_READ,MAP_SHARED,r->fd,0);
    if (r->mapping==MAP_FAILED) goto done;
    r->header=r->mapping; const OrderedRankHeader *h=r->header;
    OrderedRankHeader copy=*h; copy.header_hash=0;
    uint16_t endian=1;
    if (*(uint8_t*)&endian!=1 || memcmp(h->magic,ORDERED_RANK_MAGIC,8) || h->version!=1 ||
        h->header_bytes!=512 || h->base_n!=l->base_n || h->base_n>UINT64_C(4294967296) ||
        h->fingerprint!=l->header.fingerprint || h->source_header_hash!=l->base_tags->header.header_hash ||
        h->source_index_hash!=l->base_tags->header.index_hash || h->source_file_bytes!=l->base_tags->header.file_bytes ||
        !h->dictionary_count || h->dictionary_count>UINT32_MAX || !h->rank_bits || h->rank_bits>32 ||
        h->block_shift!=16 || h->block_count!=(h->base_n+65535)/65536 ||
        h->block_bytes!=(h->rank_bits+1)*8192 || h->dictionary_offset!=512 ||
        h->dictionary_bytes!=h->dictionary_count*8 || h->checksums_offset!=512+h->dictionary_bytes ||
        h->checksums_bytes!=h->block_count*8 ||
        h->data_offset!=((h->checksums_offset+h->checksums_bytes+4095)&~UINT64_C(4095)) ||
        h->data_bytes!=h->block_count*h->block_bytes || h->file_bytes!=h->data_offset+h->data_bytes ||
        h->file_bytes!=r->bytes || h->present_count>h->base_n || h->reserved0 ||
        XXH64(&copy,sizeof(copy),0)!=h->header_hash || !ordered_rank_name(h->field,sizeof(h->field))) goto done;
    for (unsigned i=0;i<21;i++) if (h->reserved[i]) goto done;
    size_t kindlen=strnlen(h->kind,sizeof(h->kind));
    if (kindlen==sizeof(h->kind)) goto done;
    if (strcmp(h->kind,"int64") && strcmp(h->kind,"timestamp") && strcmp(h->kind,"float64")) goto done;
    for (size_t i=kindlen+1;i<sizeof(h->kind);i++) if (h->kind[i]) goto done;
    unsigned bits=0; for (uint64_t n=h->dictionary_count;n;n>>=1) bits++;
    if (bits!=h->rank_bits) goto done;
    const char *raw=r->mapping;
    r->dictionary=(const uint64_t*)(raw+h->dictionary_offset);
    r->checksums=(const uint64_t*)(raw+h->checksums_offset);
    r->data=(const uint64_t*)(raw+h->data_offset);
    if (XXH64(r->dictionary,(size_t)h->dictionary_bytes,0)!=h->dictionary_hash ||
        XXH64(r->checksums,(size_t)h->checksums_bytes,0)!=h->checksums_hash) goto done;
    for (uint64_t i=1;i<h->dictionary_count;i++) if (r->dictionary[i]<=r->dictionary[i-1]) goto done;
    for (uint64_t i=h->checksums_offset+h->checksums_bytes;i<h->data_offset;i++) if (raw[i]) goto done;
    uint64_t present=0;
    for (uint64_t bi=0;bi<h->block_count;bi++) {
        const uint64_t *block=r->data+bi*(h->block_bytes/8);
        if (XXH64(block,(size_t)h->block_bytes,0)!=r->checksums[bi]) goto done;
        for (int w=0;w<1024;w++) {
            uint64_t combined=0; for (unsigned b=0;b<bits;b++) combined|=block[(b+1)*1024+w];
            uint64_t origin=bi*65536+(uint64_t)w*64;
            uint64_t valid=origin>=h->base_n?0:(h->base_n-origin<64?UINT64_MAX>>(64-(h->base_n-origin)):UINT64_MAX);
            if (combined!=block[w] || (combined&~valid) ||
                ordered_rank_less(block,bits,w,h->dictionary_count+1)!=block[w]) goto done;
            present+=(uint64_t)__builtin_popcountll(block[w]);
        }
    }
    if (present!=h->present_count) goto done;
    struct stat current,source;
    if (fstat(r->fd,&current) || !ordered_rank_same_stat(&current,&r->identity) ||
        fstat(l->base_tags->fd,&source) || !ordered_rank_same_stat(&source,&r->source_identity)) goto done;
    clock_gettime(CLOCK_MONOTONIC,&end);
    r->verify_ns=(uint64_t)(end.tv_sec-begin.tv_sec)*1000000000+(uint64_t)end.tv_nsec-(uint64_t)begin.tv_nsec;
    ordered_rank_clear(l->base_tags); l->base_tags->ordered_rank=r; r=NULL; rc=0;
done:
    ordered_rank_destroy(r); pthread_rwlock_unlock(&l->lock); return rc;
}
uint64_t anchor_live_ordered_rank_bytes(const AnchorLive *l) {
    const OrderedRank *r=l&&l->base_tags?l->base_tags->ordered_rank:NULL;
    return r?r->bytes+sizeof(*r):0;
}
void anchor_live_ordered_rank_state(const AnchorLive *l,uint64_t out[12]) {
    const OrderedRank *r=l&&l->base_tags?l->base_tags->ordered_rank:NULL;
    out[0]=1; out[1]=r?r->bytes+sizeof(*r):0; out[10]=r?r->verify_ns:0;
}
#ifdef FISSIONDB_EXPERIMENTAL_ORDERED_RANK_PARALLEL
int anchor_live_ordered_rank_threads_configure(AnchorLive *l,int threads) {
    if(!l||threads<1||threads>4)return -1;
    pthread_rwlock_wrlock(&l->lock);
    OrderedRank *r=l->base_tags?l->base_tags->ordered_rank:NULL;
    if(r)r->threads=threads;
    pthread_rwlock_unlock(&l->lock);return r?0:-1;
}
int anchor_live_ordered_rank_threads_get(AnchorLive *l) {
    if(!l)return -1;
    if(anchor_live_read_lock(l))return -1;
    const OrderedRank *r=l->base_tags?l->base_tags->ordered_rank:NULL;
    int threads=r?r->threads:-1;anchor_live_read_unlock(l);return threads;
}
#endif
typedef struct { uint64_t low,high; } OrderedRankInterval;
static uint64_t ordered_rank_bound(const OrderedRank *r,uint64_t value,int upper) {
    uint64_t lo=0,hi=r->header->dictionary_count;
    while (lo<hi) { uint64_t mid=lo+(hi-lo)/2;
        if (r->dictionary[mid]<value || (upper && r->dictionary[mid]==value)) lo=mid+1; else hi=mid; }
    return lo+1;
}
static int ordered_rank_interval(const OrderedRank *r,const char *key,OrderedRankInterval *out) {
    char prefix[160]; int length=snprintf(prefix,sizeof(prefix),"#ord:%s:%s:",r->header->field,r->header->kind);
    if (length<0 || (size_t)length>=sizeof(prefix) || strncmp(key,prefix,(size_t)length)) return 0;
    const char *text=key+length,*colon=strchr(text,':');
    if (!colon || colon-text<1 || colon-text>2) return 0;
    unsigned bits=0;
    for (const char *p=text;p<colon;p++) { if (*p<'0'||*p>'9') return 0; bits=bits*10+(unsigned)(*p-'0'); }
    if (bits>64 || bits%4 || (colon-text==2 && text[0]=='0') || strlen(colon+1)!=bits/4) return 0;
    uint64_t value=0;
    for (const char *p=colon+1;*p;p++) {
        unsigned digit=*p>='0'&&*p<='9'?(unsigned)(*p-'0'):*p>='a'&&*p<='f'?(unsigned)(*p-'a'+10):16;
        if (digit==16) return 0; value=(value<<4)|digit;
    }
    uint64_t low=bits?value<<(64-bits):0,high=bits==64?low:low|(UINT64_MAX>>bits);
    out->low=ordered_rank_bound(r,low,0); out->high=ordered_rank_bound(r,high,1); return 1;
}
static int ordered_rank_interval_compare(const void *aa,const void *bb) {
    const OrderedRankInterval *a=aa,*b=bb;
    return (a->low>b->low)-(a->low<b->low);
}
typedef struct { void *container; uint32_t cardinality; uint8_t type; } OrderedRankBlock;
static int ordered_rank_evaluate_block(const OrderedRank *r,uint64_t bi,uint64_t low,uint64_t high,
                                       OrderedRankBlock *result) {
#ifdef FISSIONDB_ORDERED_RANK_TEST_ALLOC_FAILURE
    if(bi==FISSIONDB_ORDERED_RANK_TEST_ALLOC_FAILURE){errno=ENOMEM;return -1;}
#endif
    const uint64_t *block=r->data+bi*(r->header->block_bytes/8);
    uint64_t words[1024];uint32_t card=0;
    ordered_rank_range(block,(unsigned)r->header->rank_bits,r->header->dictionary_count,low,high,words);
    bitset_container_t view={.cardinality=BITSET_UNKNOWN_CARDINALITY,.array=words};
    card=(uint32_t)bitset_container_compute_cardinality(&view);
    result->cardinality=card;
#ifndef FISSIONDB_EXPERIMENTAL_ORDERED_RANK_DENSE
    if(card&&card<=4096){
        array_container_t *out=array_container_create_given_capacity((int32_t)card);if(!out)return -1;
        int position=0;
        for(int w=0;w<1024;w++){uint64_t value=words[w];while(value){out->array[position++]=(uint16_t)(w*64+__builtin_ctzll(value));value&=value-1;}}
        out->cardinality=(int32_t)card;result->container=out;result->type=ARRAY_CONTAINER_TYPE_CODE;
    }else
#endif
    if(card){
        bitset_container_t *out=bitset_container_create();if(!out)return -1;
        memcpy(out->array,words,sizeof(words));out->cardinality=(int32_t)card;
        result->container=out;result->type=BITSET_CONTAINER_TYPE_CODE;
    }
    return 0;
}
static int ordered_rank_group(const AnchorLive *l,const char *const *keys,int count,
                              roaring_bitmap_t *group,AnchorFilterProfile *p) {
    const OrderedRank *r=l->base_tags->ordered_rank;
    uint64_t *stats=p?p->rank_values:NULL;
    if (stats) anchor_live_ordered_rank_state(l,stats);
    if (!r || !count || !keys || count>1024) return 0;
    /* The mapped header and dictionary are untrusted after any file change.
     * Check both identities before the first mapped read in this query. */
    struct stat initial,current_source;
    if (fstat(r->fd,&initial) || !ordered_rank_same_stat(&initial,&r->identity) ||
        fstat(l->base_tags->fd,&current_source) || !ordered_rank_same_stat(&current_source,&r->source_identity)) return -1;
    uint64_t started=base_tag_profile_now(p);
    OrderedRankInterval *intervals=malloc((size_t)count*sizeof(*intervals)); if (!intervals) return 0;
    int n=0;
    for (int i=0;i<count;i++) {
        OrderedRankInterval v;
        if (!ordered_rank_interval(r,keys[i],&v)) { free(intervals); return 0; }
        if (v.low<v.high) intervals[n++]=v;
    }
    if (stats) { stats[2]++; stats[11]+=(uint64_t)n; }
    qsort(intervals,(size_t)n,sizeof(*intervals),ordered_rank_interval_compare);
    uint64_t low=n?intervals[0].low:1,high=n?intervals[0].high:1;
    for (int i=1;i<n;i++) {
        if (intervals[i].low>high) { free(intervals); if(stats){stats[4]++;stats[7]+=base_tag_profile_now(p)-started;} return 0; }
        if (intervals[i].high>high) high=intervals[i].high;
    }
    free(intervals);
    struct stat current,source;
    if (fstat(r->fd,&current) || !ordered_rank_same_stat(&current,&r->identity) ||
        fstat(l->base_tags->fd,&source) || !ordered_rank_same_stat(&source,&r->source_identity)) return -1;
    if (stats) stats[7]+=base_tag_profile_now(p)-started;
    started=base_tag_profile_now(p);
    uint64_t cardinality=0,blocks=low<high?r->header->block_count:0;
#ifdef FISSIONDB_EXPERIMENTAL_ORDERED_RANK_PARALLEL
    uint64_t *parallel=p?p->rank_parallel_values:NULL;
    if(parallel){parallel[0]=1;parallel[1]=(uint64_t)r->threads;}
    if(blocks&&r->threads>1){
        OrderedRankBlock *results=calloc((size_t)blocks,sizeof(*results));
        if(!results)return -1;
        int failed=0,actual_threads=0;
#pragma omp parallel num_threads(r->threads) reduction(|:failed)
        {
#pragma omp single
            actual_threads=omp_get_num_threads();
#pragma omp for schedule(static)
            for(uint64_t bi=0;bi<blocks;bi++)
                if(ordered_rank_evaluate_block(r,bi,low,high,results+bi))failed=1;
        }
        if(failed){
            for(uint64_t bi=0;bi<blocks;bi++)if(results[bi].container)container_free(results[bi].container,results[bi].type);
            free(results);return -1;
        }
        for(uint64_t bi=0;bi<blocks;bi++){
            cardinality+=results[bi].cardinality;
            if(results[bi].container)ra_append(&group->high_low_container,(uint16_t)bi,results[bi].container,results[bi].type);
        }
        free(results);
        if(parallel&&(uint64_t)actual_threads>parallel[2])parallel[2]=(uint64_t)actual_threads;
    }else
#endif
    for(uint64_t bi=0;bi<blocks;bi++){
        OrderedRankBlock result={0};
        if(ordered_rank_evaluate_block(r,bi,low,high,&result))return -1;
        cardinality+=result.cardinality;
        if(result.container)ra_append(&group->high_low_container,(uint16_t)bi,result.container,result.type);
#ifdef FISSIONDB_EXPERIMENTAL_ORDERED_RANK_PARALLEL
        if(parallel&&parallel[2]<1)parallel[2]=1;
#endif
    }
#ifdef FISSIONDB_EXPERIMENTAL_ORDERED_RANK_PARALLEL
    if(parallel)parallel[3]+=blocks;
#endif
    if(stats){stats[5]+=blocks;stats[6]+=blocks*r->header->block_bytes;}
    if (stats) { stats[3]++;stats[9]+=cardinality;stats[8]+=base_tag_profile_now(p)-started; }
    if(p)base_tag_profile_add(p,8,started);
    return 1;
}

#ifdef FISSIONDB_EXPERIMENTAL_ORDERED_RANK_DENSE
#include "dense.inc"
#endif
