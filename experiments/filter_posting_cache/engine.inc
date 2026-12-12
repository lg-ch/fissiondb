/* Each cache entry is a fully validated, non-COW decoded base payload. Cache
 * hits never change the bitmap. Current metadata replacements and live tags
 * are applied to the separate group result on every query.
 */
static uint64_t filter_cache_bitmap_bytes(const roaring_bitmap_t*b){
    const roaring_array_t*a=&b->high_low_container;
    if(a->allocation_size<0||(a->flags&(ROARING_FLAG_COW|ROARING_FLAG_FROZEN)))return UINT64_MAX;
    /* Charge allocated capacities, not serialized/cardinality sizes. A 64-byte
     * allowance per allocation conservatively covers allocator rounding and
     * aligned-block overhead in the supported Linux/glibc builds. */
    uint64_t bytes=sizeof(*b)+64+(uint64_t)a->allocation_size*(sizeof(void*)+sizeof(uint16_t)+sizeof(uint8_t))+3*64;
    for(int32_t i=0;i<a->size;i++){
        uint8_t type=a->typecodes[i];const void*c=a->containers[i];
        if(type==ARRAY_CONTAINER_TYPE_CODE){const array_container_t*x=c;
            if(x->capacity<0)return UINT64_MAX;
            bytes+=sizeof(*x)+(uint64_t)x->capacity*sizeof(uint16_t)+2*64;
        }else if(type==RUN_CONTAINER_TYPE_CODE){const run_container_t*x=c;
            if(x->capacity<0)return UINT64_MAX;
            bytes+=sizeof(*x)+(uint64_t)x->capacity*sizeof(rle16_t)+2*64;
        }else if(type==BITSET_CONTAINER_TYPE_CODE){
            bytes+=sizeof(bitset_container_t)+8192+2*64;
        }else return UINT64_MAX; /* Shared/unknown ownership is never cached. */
    }
    return bytes;
}
static void filter_cache_unlink(FilterPostingCache*c,FilterPostingEntry*e){
    if(e->previous)e->previous->next=e->next;else c->first=e->next;
    if(e->next)e->next->previous=e->previous;else c->last=e->previous;
}
static void filter_cache_front(FilterPostingCache*c,FilterPostingEntry*e){
    e->previous=NULL;e->next=c->first;if(c->first)c->first->previous=e;else c->last=e;c->first=e;
}
static void filter_cache_drop(FilterPostingCache*c,FilterPostingEntry*e){
    filter_cache_unlink(c,e);c->owned-=e->owned;roaring_bitmap_free(e->bitmap);free(e);
}
static void filter_cache_clear(BaseTags*b){
    FilterPostingCache*c=&b->cache;
    while(c->last)filter_cache_drop(c,c->last);
}
int anchor_live_filter_cache_configure(AnchorLive*l,uint64_t budget){
    if(!l||!l->base_tags)return -1;
    pthread_rwlock_wrlock(&l->lock);
    FilterPostingCache*c=&l->base_tags->cache;pthread_mutex_lock(&c->mutex);
    filter_cache_clear(l->base_tags);c->budget=budget;
    pthread_mutex_unlock(&c->mutex);pthread_rwlock_unlock(&l->lock);return 0;
}
void anchor_live_filter_cache_state(const AnchorLive*l,uint64_t out[3]){
    out[0]=1;out[1]=out[2]=0;if(!l||!l->base_tags)return;
    FilterPostingCache*c=&l->base_tags->cache;pthread_mutex_lock(&c->mutex);
    out[1]=c->budget;out[2]=c->owned;pthread_mutex_unlock(&c->mutex);
}
uint64_t anchor_live_filter_cache_bytes(const AnchorLive*l){
    uint64_t out[3];anchor_live_filter_cache_state(l,out);return out[2];
}
static const roaring_bitmap_t*filter_cache_acquire_bounded(const AnchorLive*l,const BaseTagEntry*e,
                                                 AnchorFilterProfile*p,FilterPostingEntry**pin,
                                                 uint64_t uncached_limit,int*declined){
    FilterPostingCache*c=&l->base_tags->cache;uint64_t*stats=p?p->cache_values:NULL;
    uint64_t started=base_tag_profile_now(p);*pin=NULL;if(declined)*declined=0;
    pthread_mutex_lock(&c->mutex);
    if(stats){stats[0]=1;stats[1]=c->budget;stats[9]+=base_tag_profile_now(p)-started;}
    struct stat current;const struct stat*original=&c->identity;
    if(fstat(l->base_tags->fd,&current)||current.st_dev!=original->st_dev||current.st_ino!=original->st_ino||
       current.st_size!=original->st_size||current.st_mtim.tv_sec!=original->st_mtim.tv_sec||
       current.st_mtim.tv_nsec!=original->st_mtim.tv_nsec||current.st_ctim.tv_sec!=original->st_ctim.tv_sec||
       current.st_ctim.tv_nsec!=original->st_ctim.tv_nsec){pthread_mutex_unlock(&c->mutex);return NULL;}
    for(FilterPostingEntry*entry=c->first;entry;entry=entry->next){
        if(entry->offset!=e->offset||entry->size!=e->size||entry->checksum!=e->checksum)continue;
        entry->pins++;filter_cache_unlink(c,entry);filter_cache_front(c,entry);*pin=entry;
        if(stats){stats[3]++;stats[2]=c->owned;}
        pthread_mutex_unlock(&c->mutex);return entry->bitmap;
    }
    if(stats)stats[4]++;
    /* Serialize cold decodes so concurrent contexts cannot multiply the cache
     * miss temporary allocation. Fusion may retain earlier immutable pins;
     * admission below bounds its additional uncached retained ownership. */
    started=base_tag_profile_now(p);
    roaring_bitmap_t*bitmap=base_tag_read_profiled(l,e,p);
    if(stats){stats[7]+=e->size;stats[10]+=base_tag_profile_now(p)-started;}
    if(!bitmap){pthread_mutex_unlock(&c->mutex);return NULL;}
    uint64_t owned=filter_cache_bitmap_bytes(bitmap);
    if(owned!=UINT64_MAX)owned+=sizeof(FilterPostingEntry)+64;
    if(owned!=UINT64_MAX&&owned<=c->budget){
        FilterPostingEntry*victim=c->last;
        while(c->owned>c->budget-owned&&victim){
            FilterPostingEntry*previous=victim->previous;
            if(!victim->pins){filter_cache_drop(c,victim);if(stats)stats[5]++;}
            victim=previous;
        }
        if(c->owned<=c->budget-owned){
            FilterPostingEntry*entry=calloc(1,sizeof(*entry));
            if(entry){
                entry->offset=e->offset;entry->size=e->size;entry->checksum=e->checksum;
                entry->owned=owned;entry->pins=1;entry->bitmap=bitmap;
                filter_cache_front(c,entry);c->owned+=owned;*pin=entry;
                if(stats){stats[8]+=owned;stats[2]=c->owned;}
                pthread_mutex_unlock(&c->mutex);return bitmap;
            }
        }
    }
    if(stats){stats[6]++;stats[2]=c->owned;}
    uint64_t bitmap_owned=filter_cache_bitmap_bytes(bitmap);
    if(bitmap_owned>uncached_limit){
        roaring_bitmap_free(bitmap);if(declined)*declined=1;
        pthread_mutex_unlock(&c->mutex);return NULL;
    }
    pthread_mutex_unlock(&c->mutex);return bitmap;
}
static const roaring_bitmap_t*filter_cache_acquire(const AnchorLive*l,const BaseTagEntry*e,
                                                 AnchorFilterProfile*p,FilterPostingEntry**pin){
    return filter_cache_acquire_bounded(l,e,p,pin,UINT64_MAX,NULL);
}
static void filter_cache_release(const AnchorLive*l,FilterPostingEntry*pin,const roaring_bitmap_t*b){
    if(!pin){roaring_bitmap_free((roaring_bitmap_t*)b);return;}
    FilterPostingCache*c=&l->base_tags->cache;pthread_mutex_lock(&c->mutex);
    pin->pins--;pthread_mutex_unlock(&c->mutex);
}
