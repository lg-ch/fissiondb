/* Optional sparse prefix IO. Existing code buffers and original slot addresses
 * are retained. Only pages covering eligible records are read; every such page
 * is validated against the immutable sidecar before a record is scored.
 * Dense cells retain whole-cell validation and one contiguous read.
 */
#define SC_PAGE_CAP (RC_BUFFER / 4096u)
typedef struct {uint64_t offset;uint32_t length;uint8_t*data;} ScPageRead;
typedef struct {
    ScPageRead reads[SC_PAGE_CAP];uint32_t count,next,pending;
    uint8_t dense[RC_WIDTH];uint8_t*mask;size_t mask_capacity;
    uint32_t mask_offsets[RC_WIDTH];
} ScPageBatch;

static int sc_page_plan(RcIndex*x,const PgCandidate*routes,const RcBatch*b,ScPageBatch*p){
    p->count=p->next=p->pending=0;
    for(uint32_t i=0;i<b->count;i++){
        uint32_t cell=routes[b->route[i]].id,pages=b->length[i]/4096;
        uint8_t wanted[SC_PAGE_CAP];
        int selected=scpp_mask_pages(p->mask+p->mask_offsets[i],x->cells[cell].count,wanted,pages);
        if(selected<0)return -1;
        /* Sparse IO is deliberately conservative: scattered reads should save
         * at least 75% of cell pages before replacing its contiguous extent. */
        p->dense[i]=(uint64_t)selected*4>pages;
        if(p->dense[i]){
            if(p->count>=SC_PAGE_CAP)return -1;
            p->reads[p->count++]=(ScPageRead){b->offset[i],b->length[i],b->data[i]};
        }else{
            for(uint32_t first=0;first<pages;){
                if(!wanted[first]){first++;continue;}
                uint32_t end=first+1;while(end<pages&&wanted[end])end++;
                if(p->count>=SC_PAGE_CAP)return -1;
                p->reads[p->count++]=(ScPageRead){b->offset[i]+(uint64_t)first*4096,
                                               (end-first)*4096,b->data[i]+(size_t)first*4096};
                first=end;
            }
        }
    }
    return 0;
}

static int sc_page_submit(RcIndex*x,ScPageBatch*b){
    if(!x->ring_ok)return -1;
    uint32_t slots=RC_WIDTH-b->pending,remaining=b->count-b->next;
    if(slots>remaining)slots=remaining;
    if(io_uring_sq_space_left(&x->ring)<slots)return rc_abort(x);
    for(uint32_t j=0;j<slots;j++){
        uint32_t i=b->next++;ScPageRead*r=b->reads+i;
        struct io_uring_sqe*s=io_uring_get_sqe(&x->ring);if(!s)return rc_abort(x);
        io_uring_prep_read(s,x->prefix,r->data,r->length,r->offset);io_uring_sqe_set_data64(s,i);
    }
    b->pending+=slots;
    for(uint32_t submitted=0;submitted<slots;){
        int n=io_uring_submit(&x->ring);if(n==-EINTR)continue;if(n<=0)return rc_abort(x);submitted+=(uint32_t)n;
    }
    return 0;
}

static int sc_page_wait(RcIndex*x,ScPageBatch*b){
    while(b->pending){
        struct io_uring_cqe*c=NULL;int e=io_uring_wait_cqe(&x->ring,&c);if(e==-EINTR)continue;
        if(e||!c)return rc_abort(x);
        uint64_t i=io_uring_cqe_get_data64(c);int bad=i>=b->next||i>=b->count||c->res<0||
            (i<b->count&&(uint32_t)c->res!=b->reads[i].length);
        io_uring_cqe_seen(&x->ring,c);b->pending--;
        if(bad)return rc_abort(x);
        if(sc_page_submit(x,b))return -1;
    }
    return b->next==b->count?0:-1;
}

static int sc_page_masks(ScCatPlan*filter,const PgCandidate*routes,const RcBatch*b,
                         ScPageBatch*p,ScPageBatch*other){
    filter->mask=p->mask;filter->mask_capacity=p->mask_capacity;
    int e=scf_batch_masks(filter,routes,b,p->mask_offsets);
    p->mask=filter->mask;p->mask_capacity=filter->mask_capacity;
    filter->stats->scratch_bytes=filter->initial_scratch+filter->payload_capacity+filter->lookup_capacity+
        p->mask_capacity+other->mask_capacity+2*sizeof(ScPageBatch);
    return e;
}

static int sc_score_prefix_pages(RcIndex*x,ScPrefixPages*pages,ScCatPlan*filter,
        const PgCandidate*routes,uint32_t rn,RcWeights*weights,RcCandidate*hits,
        uint32_t*hn,uint32_t pool,RcStats*st){
    RcBatch batch[2]={{0}};ScPageBatch*p=calloc(2,sizeof(*p));
    if(!p)return -2;
    uint32_t next=0;int current=0,result=-7;
    sc_prepare(x,routes,rn,&next,batch,0);
    double t=now_ms();
    if(batch[0].count&&(sc_page_masks(filter,routes,batch,p,p+1)||sc_page_plan(x,routes,batch,p)))goto done;
    st->score_ms+=now_ms()-t;t=now_ms();
    if(sc_page_submit(x,p))goto done;st->read_ms+=now_ms()-t;
    while(batch[current].count){
        int other=1-current;sc_prepare(x,routes,rn,&next,batch+other,other);
        t=now_ms();
        /* Prepare next metadata while current prefix pages are in flight. Two
         * bounded masks keep the current batch intact during that preparation. */
        if(batch[other].count&&(sc_page_masks(filter,routes,batch+other,p+other,p+current)||
                                  sc_page_plan(x,routes,batch+other,p+other)))goto done;
        st->score_ms+=now_ms()-t;t=now_ms();
        if(sc_page_wait(x,p+current))goto done;
        if(batch[other].count&&sc_page_submit(x,p+other))goto done;
        st->read_ms+=now_ms()-t;t=now_ms();
        RcBatch*b=batch+current;ScPageBatch*pb=p+current;
        /* Validation is per page, including both pages for boundary records.
         * Dense fallback also preserves the existing whole-cell checksum. */
        for(uint32_t i=0;i<pb->count;i++){
            ScPageRead*r=pb->reads+i;
            for(uint32_t off=0;off<r->length;off+=4096)
                if(scpp_verify_page(pages,(r->offset+off)/4096,r->data+off))goto done;
            st->stage1_reads++;st->stage1_bytes+=r->length;
        }
        for(uint32_t i=0;i<b->count;i++){
            uint32_t r=b->route[i],k=routes[r].id;RcCell*c=x->cells+k;RcWeights*w=weights+r;
            const RcPrefix*prefix=(const RcPrefix*)b->data[i];
            if(pb->dense[i]&&XXH64(prefix,(size_t)c->count*sizeof(RcPrefix),k)!=c->checksum)goto done;
            const uint8_t*mask=pb->mask+pb->mask_offsets[i];
            for(uint32_t j=0;j<c->count;j++){
                if(!mask[j])continue;
                st->stage1_scored++;
                int dot=2*score_tq1(prefix[j].code,w->weights,64,RC_BITS)-w->prefix_sum;
                float score=x->prefix_scale*dot*w->scale*h2f(prefix[j].gain)+h2f(prefix[j].beta)*w->qa;
                if(!isfinite(score)){result=-4;goto done;}
                if(x->early_reject&&*hn==pool&&score<=hits[0].score)continue;
                RcCandidate v={.p=prefix[j],.position=j,.route=r,.score=score};rc_offer(hits,hn,pool,v);
            }
        }
        st->score_ms+=now_ms()-t;current=other;
    }
    result=0;
done:
    if(p[0].pending||p[1].pending)rc_abort(x);
    /* Filter owns the metadata payload/ring; this stage owns both masks. */
    filter->mask=NULL;filter->mask_capacity=0;
    free(p[0].mask);free(p[1].mask);free(p);return result;
}
