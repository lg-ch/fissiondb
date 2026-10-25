#include <omp.h>
#ifndef FISSIONDB_EXPERIMENTAL_INGEST_GRAPH_MIN_CELLS
#define FISSIONDB_EXPERIMENTAL_INGEST_GRAPH_MIN_CELLS 4096u
#endif
#ifndef FISSIONDB_EXPERIMENTAL_INGEST_GRAPH_DEGREE
#define FISSIONDB_EXPERIMENTAL_INGEST_GRAPH_DEGREE 16u
#endif
#ifndef FISSIONDB_EXPERIMENTAL_INGEST_GRAPH_BUILD_EF
#define FISSIONDB_EXPERIMENTAL_INGEST_GRAPH_BUILD_EF 128u
#endif
/* Compile-time prototype only. All graph mutations are serialized with append
 * routing by publish_mutex. Search keeps the exhaustive representative scan.
 * No graph data are persisted; reopening rebuilds the derived router lazily. */
static uint64_t fission_graph_allocation(const LiveFission*f){
    Router*r=f->ingest_graph;if(!r)return 0;
    uint64_t bytes=fission_route_graph_bytes(r)+fission_route_builder_bytes(r)+(uint64_t)f->ingest_threads*sizeof(Work*);
    for(int i=1;i<f->ingest_threads;i++)bytes+=fission_route_work_bytes(f->ingest_work[i]);
    return bytes;
}
static uint64_t fission_graph_bytes(const LiveFission*f){return __atomic_load_n(&f->ingest_graph_owned_bytes,__ATOMIC_RELAXED);}
static void fission_graph_clear(LiveFission*f){
    __atomic_store_n(&f->ingest_graph_owned_bytes,0,__ATOMIC_RELAXED);
    if(f->ingest_work){for(int i=1;i<f->ingest_threads;i++)work_free(f->ingest_work[i]);free(f->ingest_work);}
    f->ingest_work=NULL;fission_route_graph_free(f->ingest_graph);f->ingest_graph=NULL;
}
static void fission_graph_sync(AnchorLive*l){
    LiveFission*f=l->fission;if(f->K<FISSIONDB_EXPERIMENTAL_INGEST_GRAPH_MIN_CELLS)return;
    if(!f->ingest_graph){
        f->ingest_graph=fission_route_graph_create(f->centers,f->scales,f->maximum,f->ops.center_dim,FISSIONDB_EXPERIMENTAL_INGEST_GRAPH_DEGREE,FISSIONDB_EXPERIMENTAL_INGEST_GRAPH_BUILD_EF);
        if(!f->ingest_graph)return;
        f->ingest_work=calloc(f->ingest_threads,sizeof(Work*));if(!f->ingest_work){fission_graph_clear(f);return;}
        f->ingest_work[0]=f->ingest_graph->graph.builder;
        for(int i=1;i<f->ingest_threads;i++)if(!(f->ingest_work[i]=work_new(f->maximum))){fission_graph_clear(f);return;}
        __atomic_store_n(&f->ingest_graph_owned_bytes,fission_graph_allocation(f),__ATOMIC_RELAXED);
    }
    Router*r=f->ingest_graph;r->graph.vectors=f->centers;r->graph.scales=f->scales;
    if(fission_route_graph_add(r,f->K))fission_graph_clear(f);
}
static void fission_graph_split(AnchorLive*l,uint32_t parent){
    LiveFission*f=l->fission;if(!f->ingest_graph)return;
    fission_graph_sync(l);
    if(f->ingest_graph&&fission_route_graph_repair(f->ingest_graph,parent))fission_graph_clear(f);
}
static int fission_graph_pick(LiveFission*f,const int8_t*q,uint32_t pick[2]){
    if(!f->ingest_graph){__atomic_add_fetch(&f->scan_routes,1,__ATOMIC_RELAXED);return 0;}
    int thread=omp_in_parallel()?omp_get_thread_num():0;
    if(thread>=f->ingest_threads)return 0;
    float scores[2];uint64_t dots=0;
    uint32_t ef=FISSIONDB_EXPERIMENTAL_INGEST_GRAPH_EF;if(ef>f->K)ef=f->K;
    if(fission_route_graph_query(f->ingest_graph,f->ingest_work[thread],q,ef,pick,scores,&dots)){
        __atomic_add_fetch(&f->scan_routes,1,__ATOMIC_RELAXED);return 0;
    }
    __atomic_add_fetch(&f->graph_routes,1,__ATOMIC_RELAXED);
    __atomic_add_fetch(&f->graph_dots,dots,__ATOMIC_RELAXED);return 1;
}
int anchor_live_experimental_graph_stats(AnchorLive*l,uint64_t out[4]){
    if(!l||!l->fission||!out||anchor_live_read_lock(l))return -1;
    LiveFission*f=l->fission;
    out[0]=fission_graph_bytes(f);out[1]=__atomic_load_n(&f->graph_routes,__ATOMIC_RELAXED);out[2]=__atomic_load_n(&f->scan_routes,__ATOMIC_RELAXED);out[3]=__atomic_load_n(&f->graph_dots,__ATOMIC_RELAXED);
    anchor_live_read_unlock(l);return 0;
}
