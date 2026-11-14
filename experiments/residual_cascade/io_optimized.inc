#ifndef RC_IO_OPTIMIZED_INC
#define RC_IO_OPTIMIZED_INC
/* Optional immutable-cascade suffix scheduling. Include after rc_prepare.
 * The shortlist, original residual codes, checksums and scoring order are not
 * changed. gap_pages == 0 never reads a page absent from the original request
 * set. Consecutive pages are issued as one O_DIRECT extent. Two existing IO
 * buffers overlap checksum/copy work with the next extent batch.
 */
typedef struct {
    RcBatch io;
    uint32_t starts[RC_WIDTH],ends[RC_WIDTH];
} RcSuffixBatch;

/* needs is sorted by page, with duplicate page requests retained for assembly.
 * starts/ends refer to needs, not unique pages. Each request occupies its own
 * aligned, disjoint region of the selected existing IO buffer. */
static int rc_suffix_prepare(RcIndex*x,const RcNeed*needs,uint32_t nn,uint32_t*next,
                             RcSuffixBatch*b,int buffer,uint32_t max_run_pages,
                             uint32_t gap_pages){
    if(b->io.pending||buffer<0||buffer>1||!max_run_pages||
       max_run_pages>RC_BUFFER/4096)return -1;
    b->io.count=0;uint32_t used=0;
    while(*next<nn&&b->io.count<RC_WIDTH&&used<=RC_BUFFER-4096){
        uint32_t i=b->io.count,first=*next;uint64_t start=needs[first].page,last=start;
        if(start>=x->m.suffix_bytes/4096)return -1;
        do{(*next)++;}while(*next<nn&&needs[*next].page==last);
        while(*next<nn){
            uint64_t page=needs[*next].page;
            if(page<=last||page>=x->m.suffix_bytes/4096)return -1;
            uint64_t pages=page-start+1;
            if(page-last-1>gap_pages||pages>max_run_pages||pages*4096>RC_BUFFER-used)break;
            last=page;do{(*next)++;}while(*next<nn&&needs[*next].page==last);
        }
        b->starts[i]=first;b->ends[i]=*next;
        b->io.offset[i]=start*4096;b->io.length[i]=(uint32_t)((last-start+1)*4096);
        b->io.data[i]=x->io[buffer]+used;used+=b->io.length[i];b->io.count++;
    }
    return 0;
}

static int rc_suffix_copy(RcIndex*x,const PgCandidate*routes,const RcCandidate*hits,
                          RcSecondary*tails,const RcNeed*needs,const RcSuffixBatch*b){
    for(uint32_t i=0;i<b->io.count;i++){
        const uint8_t*data=b->io.data[i];uint64_t first_page=b->io.offset[i]/4096;
        for(uint32_t off=0;off<b->io.length[i];off+=4096){
            uint64_t page=first_page+off/4096;
            if(XXH64(data+off,4096,page)!=x->checksums[page])return -5;
        }
        for(uint32_t j=b->starts[i];j<b->ends[i];j++){
            const RcNeed*n=needs+j;const RcCandidate*c=hits+n->candidate;
            uint64_t at=x->cells[routes[c->route].id].suffix+
                        (uint64_t)c->position*sizeof(RcSecondary);
            uint64_t relative_page=n->page*4096-b->io.offset[i];
            if(relative_page>=b->io.length[i]||n->part>1)return -1;
            const uint8_t*page=data+relative_page;
            uint32_t off=at%4096,len=sizeof(*tails);
            if(off+len>4096)len=4096-off;
            if(n->part)memcpy((uint8_t*)(tails+n->candidate)+len,page,sizeof(*tails)-len);
            else memcpy(tails+n->candidate,page+off,len);
        }
    }
    return 0;
}

/* A single batch is pending at a time: completion of n is drained before n+1
 * is submitted, then CPU processing of n runs while n+1 is outstanding.
 * This permits the existing rc_submit/rc_wait completion tags unchanged. */
static int rc_fetch_suffix_optimized(RcIndex*x,const PgCandidate*routes,
                                     const RcCandidate*hits,RcSecondary*tails,
                                     const RcNeed*needs,uint32_t nn,RcStats*st,
                                     uint32_t max_run_pages,uint32_t gap_pages,
                                     int overlap){
    RcSuffixBatch batch[2]={0};uint32_t next=0;int current=0,result=-1;
    if(!nn)return 0;
    double t=now_ms();
    if(rc_suffix_prepare(x,needs,nn,&next,batch,0,max_run_pages,gap_pages)||
       rc_submit(x,&batch[0].io,x->suffix)||rc_wait(x,&batch[0].io,0))goto done;
    st->read_ms+=now_ms()-t;
    while(batch[current].io.count){
        int other=1-current;result=-1;t=now_ms();
        if(rc_suffix_prepare(x,needs,nn,&next,batch+other,other,max_run_pages,gap_pages))goto done;
        if(overlap&&batch[other].io.count&&rc_submit(x,&batch[other].io,x->suffix))goto done;
        st->read_ms+=now_ms()-t;t=now_ms();
        result=rc_suffix_copy(x,routes,hits,tails,needs,batch+current);
        st->score_ms+=now_ms()-t;if(result)goto done;
        st->stage2_reads+=batch[current].io.count;
        for(uint32_t i=0;i<batch[current].io.count;i++)st->stage2_bytes+=batch[current].io.length[i];
        t=now_ms();
        if(batch[other].io.count){
            if(!overlap&&rc_submit(x,&batch[other].io,x->suffix)){result=-1;goto done;}
            if(rc_wait(x,&batch[other].io,0)){result=-1;goto done;}
        }
        st->read_ms+=now_ms()-t;current=other;
    }
    result=0;
done:
    if(batch[0].io.pending||batch[1].io.pending)rc_abort(x);
    return result;
}

#endif
