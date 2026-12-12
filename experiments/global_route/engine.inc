/* Opt-in frozen-only two-phase routing. No live overlay may be omitted.
 * A token belongs to this context and one exact input-vector byte sequence.
 * Re-routing, an ordinary search, or one successful execution consumes it.
 * The native caller must serialize a context and never use a freed handle. */
static uint64_t global_route_serial;

static int global_route_compare(const void* a,const void* b) {
    const ScId* x=a;const ScId* y=b;
    if(x->s!=y->s)return x->s>y->s?-1:1;
    return x->id<y->id?-1:x->id>y->id;
}

/* Worst candidate at the root; O(K log probes), deterministic cell-ID ties. */
static void global_route_offer(ScId* heap,int* count,int capacity,ScId value) {
    int at;
    if(*count<capacity){
        at=(*count)++;heap[at]=value;
        while(at){
            int parent=(at-1)/2;
            if(global_route_compare(&heap[at],&heap[parent])<=0)break;
            ScId tmp=heap[parent];heap[parent]=heap[at];heap[at]=tmp;at=parent;
        }
        return;
    }
    if(global_route_compare(&value,&heap[0])>=0)return;
    heap[0]=value;at=0;
    for(;;){
        int left=at*2+1;if(left>=*count)break;
        int worst=left,right=left+1;
        if(right<*count&&global_route_compare(&heap[right],&heap[left])>0)worst=right;
        if(global_route_compare(&heap[worst],&heap[at])<=0)break;
        ScId tmp=heap[at];heap[at]=heap[worst];heap[worst]=tmp;at=worst;
    }
}

int anchor_query_route_frozen(AnchorQuery* c,const float* vector,int limit,
                            uint32_t* ids,float* scores,uint64_t* token) {
    if(!c||c->failed||!vector||!ids||!scores||!token||limit<1||limit>c->nprobe||limit>4096)return -1;
    c->global_ready=0;
    const AnchorIndex* idx=c->index;
    /* Reject even an empty live handle: metadata and overrides are mutable. */
    if(idx->live||c->s3url||c->threads!=1||c->policy_min)return -3;
    int dim=idx->meta.dim,K=idx->meta.K;double norm=0;
    for(int d=0;d<idx->meta.input_dim;d++){
        if(!isfinite(vector[d]))return -1;
        norm+=(double)vector[d]*vector[d];
    }
    if(norm<=0||!isfinite(norm))return -1;
    if(!c->global_candidates){
        uint64_t bytes=(uint64_t)c->nprobe*sizeof(ScId)+(uint64_t)K*sizeof(float);
        uint64_t buffers=c->blk_cap+c->res_capacity*(c->res_buffer[1]?2:1);
        if(c->block_limit<buffers||bytes>c->block_limit-buffers)return -2;
        ScId* candidates=malloc((size_t)c->nprobe*sizeof(ScId));
        float* norms=malloc((size_t)K*sizeof(float));
        if(!candidates||!norms){free(candidates);free(norms);return -2;}
        for(int k=0;k<K;k++){
            double n2=0;
            for(int d=0;d<dim;d++){
                double v=idx->a8_mode?idx->A8[(size_t)k*dim+d]:idx->A[(size_t)k*dim+d];
                n2+=v*v;
            }
            if(n2<=0||!isfinite(n2)){free(candidates);free(norms);return -1;}
            norms[k]=(float)(1/sqrt(n2));
        }
        c->global_candidates=candidates;c->global_inverse_norms=norms;c->block_limit-=bytes;
    }
    double inverse=1/sqrt(norm);
    for(int d=0;d<dim;d++)c->qn[d]=d<idx->meta.input_dim?(float)(vector[d]*inverse):0;
    int kept=0;
    for(int k=0;k<K;k++){
        float dot=0;
        if(idx->a8_mode){
            const int8_t* a=idx->A8+(size_t)k*dim;
            #pragma omp simd reduction(+:dot)
            for(int d=0;d<dim;d++)dot+=c->qn[d]*(float)a[d];
        }else dot=dotf(c->qn,idx->A+(size_t)k*dim,dim);
        /* These are comparable normalized float scores, never raw int8 dots. */
        float score=fmaxf(-1,fminf(1,dot*c->global_inverse_norms[k]));
        global_route_offer(c->global_candidates,&kept,limit,(ScId){score,(uint32_t)k});
    }
    qsort(c->global_candidates,kept,sizeof(ScId),global_route_compare);
    for(int i=0;i<kept;i++){ids[i]=c->global_candidates[i].id;scores[i]=c->global_candidates[i].s;}
    c->global_limit=kept;c->global_query_hash=XXH64(vector,(size_t)idx->meta.input_dim*4,90721);
    c->global_token=__atomic_add_fetch(&global_route_serial,1,__ATOMIC_SEQ_CST);
    c->global_ready=1;*token=c->global_token;return kept;
}

int anchor_query_search_routed(AnchorQuery* c,const float* vector,uint64_t token,
    const uint32_t* cells,int ncells,int top_k,const uint32_t* allowed_ids,int nallowed,
    uint32_t* ids,float* scores,AnchorStats* stats) {
    if(!c||c->failed||!vector||ncells<0||ncells>c->nprobe||(ncells&&!cells))return -1;
    if(c->index->live||c->s3url||c->threads!=1||c->policy_min)return -3;
    if(!c->global_ready||token!=c->global_token||
       XXH64(vector,(size_t)c->index->meta.input_dim*4,90721)!=c->global_query_hash)return -4;
    for(int i=0;i<ncells;i++){
        for(int j=0;j<i;j++)if(cells[j]==cells[i])return -1;
        int found=0;
        for(int j=0;j<c->global_limit;j++)if(cells[i]==c->global_candidates[j].id){
            c->cand[i]=c->global_candidates[j];found=1;break;
        }
        if(!found)return -1;
    }
    qsort(c->cand,ncells,sizeof(ScId),global_route_compare);
    c->global_ready=0;c->global_active=1;c->global_count=ncells;
    int result=anchor_query_search_filtered(c,vector,top_k,allowed_ids,nallowed,NULL,NULL,0,ids,scores,stats);
    c->global_active=0;return result;
}
