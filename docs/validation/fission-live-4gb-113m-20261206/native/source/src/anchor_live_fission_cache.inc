/* Shared, explicitly budgeted snapshot of used cell records. The live RW
 * lock pins its pointers during search. Publication invalidates changed cells;
 * those cells use the unchanged bounded direct-IO path until an explicit reload.
 * No code is deduplicated across anchors. No allocator state is persisted. */
static void fission_cache_invalidate(LiveFission*f,uint32_t cell){
    if(f->code_cache&&cell<f->code_cache->cells)f->code_cache->ranges[cell].valid=0;
}
static const uint8_t* fission_cache_cell(const LiveFission*f,uint32_t cell){
    const FissionCodeCache*c=f->code_cache;
    if(!c||cell>=c->cells||!c->ranges[cell].valid||c->ranges[cell].count!=f->cells[cell].count)return NULL;
    return (const uint8_t*)c+c->ranges[cell].offset;
}
static uint64_t fission_cache_required(const LiveFission*f,uint64_t*records){
    *records=0;for(uint32_t k=0;k<f->K;k++)*records+=f->cells[k].count;
    uint64_t header=sizeof(FissionCodeCache)+(uint64_t)f->K*sizeof(FissionCachedCell);
    if(*records>(UINT64_MAX-header)/FISSION_ENTRY)return UINT64_MAX;
    return header+*records*FISSION_ENTRY;
}
int anchor_live_cache_codes(AnchorLive*l,uint64_t budget){
    if(!l||!l->fission)return -1;
    pthread_rwlock_wrlock(&l->lock);LiveFission*f=l->fission;int rc=-1;
    if(l->poisoned)goto done;
    if(!budget){free(f->code_cache);f->code_cache=NULL;rc=0;goto done;}
    uint64_t records,needed=fission_cache_required(f,&records);
    if(needed==UINT64_MAX||needed>SIZE_MAX||needed>budget){rc=-2;goto done;}
    /* Release the old allocation before loading its replacement: refreshing
       never needs two payload copies. A failed reload safely leaves NVMe mode. */
    free(f->code_cache);f->code_cache=NULL;
    FissionCodeCache*c=malloc((size_t)needed);if(!c){rc=-2;goto done;}
    size_t header=sizeof(*c)+(size_t)f->K*sizeof(FissionCachedCell);memset(c,0,header);
    c->budget=budget;c->allocated=needed;c->payload=records*FISSION_ENTRY;c->cells=f->K;
    uint64_t at=header;
    for(uint32_t k=0;k<f->K;k++){
        uint64_t bytes=(uint64_t)f->cells[k].count*FISSION_ENTRY;
        c->ranges[k]=(FissionCachedCell){at,f->cells[k].count,1};
        if(bytes){
            uint8_t*dst=(uint8_t*)c+at;
            if(read_all(f->fd,dst,(size_t)bytes,(uint64_t)f->cells[k].head*FISSION_CHUNK*FISSION_ENTRY)){free(c);goto done;}
            for(uint32_t j=0;j<f->cells[k].count;j++){
                uint32_t crc;memcpy(&crc,dst+(size_t)j*FISSION_ENTRY+80,4);
                if(XXH32(dst+(size_t)j*FISSION_ENTRY,80,k)!=crc){free(c);goto done;}
            }
        }
        at+=bytes;
    }
    f->code_cache=c;rc=0;
done:pthread_rwlock_unlock(&l->lock);return rc;
}
uint64_t anchor_live_code_cache_bytes(const AnchorLive*l){
    if(!l)return 0;
    pthread_rwlock_rdlock((pthread_rwlock_t*)&l->lock);
    uint64_t bytes=l->fission&&l->fission->code_cache?l->fission->code_cache->allocated:0;
    pthread_rwlock_unlock((pthread_rwlock_t*)&l->lock);return bytes;
}
int anchor_live_code_cache_stats(AnchorLive*l,uint64_t out[7]){
    if(!l||!out||anchor_live_read_lock(l))return -1;
    if(!l->fission){anchor_live_read_unlock(l);return -1;}
    LiveFission*f=l->fission;FissionCodeCache*c=f->code_cache;memset(out,0,7*sizeof(*out));
    out[5]=fission_cache_required(f,out+6);
    if(c){out[0]=c->budget;out[1]=c->allocated;out[2]=c->payload;
        for(uint32_t k=0;k<c->cells;k++)if(c->ranges[k].valid){out[3]++;out[4]+=c->ranges[k].count;}}
    anchor_live_read_unlock(l);return 0;
}
