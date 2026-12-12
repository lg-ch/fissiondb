/* Opt-in frozen-anchor assignment experiment. The graph borrows immutable A8
 * bytes. Constant scales preserve the old integer-dot ranking exactly; graph
 * traversal only changes which anchors are visited. Journal formats, live-cell
 * routing, and query routing are unchanged. No graph data are persisted.
 *
 * A per-index mutex serializes graph construction/query scratch; no journal
 * lock is held while routing. As with other index APIs, close must not overlap
 * any call. prepare() is explicit: reopening defaults to exhaustive routing.
 */
void* frozen_route_graph_create(const int8_t*,const float*,uint32_t,uint32_t,uint32_t,uint32_t);
void frozen_route_graph_free(void*);
void* frozen_route_work_create(void*);
void frozen_route_work_free(void*);
int frozen_route_graph_add(void*,uint32_t);
int frozen_route_graph_query(void*,void*,const int8_t*,uint32_t,uint32_t*,float*,uint64_t*);
uint64_t frozen_route_graph_bytes(void*);
uint64_t frozen_route_work_bytes(void*);
uint64_t frozen_route_builder_bytes(void*);

static uint64_t frozen_route_now(void){
    struct timespec ts;clock_gettime(CLOCK_MONOTONIC,&ts);
    return (uint64_t)ts.tv_sec*UINT64_C(1000000000)+(uint64_t)ts.tv_nsec;
}
static void frozen_route_add_stat(AnchorIndex*idx,unsigned i,uint64_t value){
    __atomic_add_fetch(&idx->frozen_stats[i],value,__ATOMIC_RELAXED);
}
static void frozen_route_clear(AnchorIndex*idx){
    frozen_route_work_free(idx->frozen_work);idx->frozen_work=NULL;
    frozen_route_graph_free(idx->frozen_graph);idx->frozen_graph=NULL;
    free(idx->frozen_scales);idx->frozen_scales=NULL;
    idx->frozen_ef=idx->frozen_degree=idx->frozen_build_ef=0;
    __atomic_store_n(&idx->frozen_stats[8],0,__ATOMIC_RELAXED);
}
/* ef=0 selects exhaustive routing. Other profiles require A8, M=2 and a
 * supported dimension. A failure preserves the previous working profile.
 * Changing ef with the same degree/build_ef reuses the already built graph. */
int anchor_index_experimental_frozen_prepare(AnchorIndex*idx,uint32_t ef,uint32_t degree,uint32_t build_ef){
    if(!idx||!idx->frozen_mutex_ready)return -1;
    if(ef&&(!idx->a8_mode||idx->meta.M!=2||idx->meta.K<2||idx->meta.dim>2048||
       ef<2||ef>(uint32_t)idx->meta.K||degree<4||degree>64||build_ef<degree||build_ef>4096))return -1;
    pthread_mutex_lock(&idx->frozen_mutex);
    if(!ef){frozen_route_clear(idx);pthread_mutex_unlock(&idx->frozen_mutex);return 0;}
    if(idx->frozen_graph&&idx->frozen_degree==degree&&idx->frozen_build_ef==build_ef){
        idx->frozen_ef=ef;pthread_mutex_unlock(&idx->frozen_mutex);return 0;
    }
    uint64_t started=frozen_route_now();frozen_route_add_stat(idx,10,1);
    float*scales=malloc((size_t)idx->meta.K*sizeof(float));void*graph=NULL,*work=NULL;
    if(scales){
        for(int k=0;k<idx->meta.K;k++)scales[k]=1.0f;
        graph=frozen_route_graph_create(idx->A8,scales,(uint32_t)idx->meta.K,(uint32_t)idx->meta.dim,degree,build_ef);
    }
    int rc=-1;
    if(graph&&!frozen_route_graph_add(graph,(uint32_t)idx->meta.K))work=frozen_route_work_create(graph);
    if(work){
        frozen_route_clear(idx);idx->frozen_graph=graph;idx->frozen_work=work;idx->frozen_scales=scales;
        idx->frozen_ef=ef;idx->frozen_degree=degree;idx->frozen_build_ef=build_ef;
        uint64_t bytes=(uint64_t)idx->meta.K*sizeof(float)+frozen_route_graph_bytes(graph)+
            frozen_route_builder_bytes(graph)+frozen_route_work_bytes(work);
        __atomic_store_n(&idx->frozen_stats[8],bytes,__ATOMIC_RELAXED);rc=0;
    }else{frozen_route_graph_free(graph);free(scales);}
    frozen_route_add_stat(idx,9,frozen_route_now()-started);
    pthread_mutex_unlock(&idx->frozen_mutex);return rc;
}
/* Attempted calls/rows include inputs rejected before publication. Time fields
 * accumulate wall-clock ns per operation, and therefore may overlap across
 * concurrent writers. route_ns includes route_lock_wait_ns (a subset).
 * owned_bytes includes graph, builder/query scratch, and constant scales;
 * it excludes the already resident borrowed anchors. */
int anchor_index_experimental_frozen_stats(AnchorIndex*idx,uint64_t out[12]){
    if(!idx||!out)return -1;
    for(int i=0;i<12;i++)out[i]=__atomic_load_n(&idx->frozen_stats[i],__ATOMIC_RELAXED);
    return 0;
}
static void frozen_route_exact(AnchorIndex*idx,const float*unit,const int8_t*q8,uint32_t*chosen){
    int M=idx->meta.M,dim=idx->meta.dim;
    float scores[4]={-INFINITY,-INFINITY,-INFINITY,-INFINITY};
    for(int k=0;k<idx->meta.K;k++){
        float value=idx->a8_mode?(float)doti8(q8,idx->A8+(size_t)k*dim,dim):dotf(unit,idx->A+(size_t)k*dim,dim);
        if(value>scores[M-1]){
            int j=M-1;while(j>0&&value>scores[j-1]){scores[j]=scores[j-1];chosen[j]=chosen[j-1];j--;}
            scores[j]=value;chosen[j]=(uint32_t)k;
        }
    }
}
static void frozen_route_pick(AnchorIndex*idx,const float*unit,const int8_t*q8,uint32_t*chosen){
    uint64_t started=frozen_route_now(),dots=0,wait_start=started;
    pthread_mutex_lock(&idx->frozen_mutex);
    frozen_route_add_stat(idx,11,frozen_route_now()-wait_start);
    float scores[2];int used=idx->frozen_graph&&
        !frozen_route_graph_query(idx->frozen_graph,idx->frozen_work,q8,idx->frozen_ef,chosen,scores,&dots);
    pthread_mutex_unlock(&idx->frozen_mutex);
    if(used){frozen_route_add_stat(idx,5,1);frozen_route_add_stat(idx,7,dots);}
    else{frozen_route_exact(idx,unit,q8,chosen);frozen_route_add_stat(idx,6,1);}
    frozen_route_add_stat(idx,3,frozen_route_now()-started);
}
/* Diagnostic only; does not alter insertion timing counters or durable state.
 * Returns both selected pairs using the exact same normalization/quantization
 * as insertion. Dot count is zero when no graph is prepared. */
int anchor_index_experimental_frozen_route_pair(AnchorIndex*idx,const float*vector,uint32_t graph_pair[2],uint32_t exact_pair[2],uint64_t*dots){
    if(!idx||!vector||!graph_pair||!exact_pair||!dots||idx->meta.M!=2)return -1;
    int dim=idx->meta.dim,input_dim=idx->meta.input_dim;
    float*unit=malloc((size_t)dim*4);int8_t*q8=malloc(dim);
    if(!unit||!q8){free(unit);free(q8);return -1;}
    double norm=0;int rc=-1;
    for(int d=0;d<input_dim;d++){if(!isfinite(vector[d]))goto done;norm+=(double)vector[d]*vector[d];}
    if(norm<=0)goto done;
    double magnitude=sqrt(norm);float mx=0;
    for(int d=0;d<dim;d++){unit[d]=d<input_dim?(float)(vector[d]/magnitude):0;mx=fmaxf(mx,fabsf(unit[d]));}
    for(int d=0;d<dim;d++)q8[d]=(int8_t)lrintf(unit[d]*(127.f/(mx+1e-9f)));
    frozen_route_exact(idx,unit,q8,exact_pair);*dots=0;
    pthread_mutex_lock(&idx->frozen_mutex);float scores[2];
    int used=idx->frozen_graph&&!frozen_route_graph_query(idx->frozen_graph,idx->frozen_work,q8,idx->frozen_ef,graph_pair,scores,dots);
    pthread_mutex_unlock(&idx->frozen_mutex);
    if(!used)memcpy(graph_pair,exact_pair,2*sizeof(uint32_t));
    rc=0;
 done:free(unit);free(q8);return rc;
}
