/* Exact graph topology, routes, ties, updates and guard-page arithmetic parity.
 * Include the implementation to compare derived topology as well as outputs. */
#define _GNU_SOURCE
#include <assert.h>
#include <sys/mman.h>
#include <unistd.h>
#include "../experiments/ingest_graph/router.c"
static uint32_t random_state=91271;
static uint32_t next_random(void){random_state=random_state*1664525u+1013904223u;return random_state;}
static void same_graph(Router*a,Router*b){
    Graph*x=&a->graph,*y=&b->graph;
    assert(x->count==y->count&&x->entry==y->entry&&x->top==y->top&&x->high_count==y->high_count);
    assert(!memcmp(x->low,y->low,(size_t)x->capacity*x->degree*4));
    assert(!memcmp(x->high,y->high,x->high_count*4));
}
int main(void){
    unsigned comparisons=0;long page=sysconf(_SC_PAGESIZE);assert(page>=4096);
    uint8_t*ma=mmap(NULL,page*2,PROT_READ|PROT_WRITE,MAP_PRIVATE|MAP_ANONYMOUS,-1,0);
    uint8_t*mb=mmap(NULL,page*2,PROT_READ|PROT_WRITE,MAP_PRIVATE|MAP_ANONYMOUS,-1,0);
    assert(ma!=MAP_FAILED&&mb!=MAP_FAILED&&!mprotect(ma+page,page,PROT_NONE)&&!mprotect(mb+page,page,PROT_NONE));
    for(int dim=1;dim<=2048;dim++){
        int8_t*a=(int8_t*)ma+page-dim,*b=(int8_t*)mb+page-dim;
        for(int variant=0;variant<4;variant++){
            int64_t expected=0;
            for(int j=0;j<dim;j++){a[j]=variant==0?-128:variant==1?127:(int8_t)(next_random() >> 24);b[j]=variant<2?a[j]:(int8_t)(next_random() >> 24);expected+=(int)a[j]*b[j];}
            graph_simd_disabled=1;assert(dot(a,b,dim)==expected);
            graph_simd_disabled=0;assert(dot(a,b,dim)==expected);comparisons++;
        }
    }
    assert(!munmap(ma,page*2)&&!munmap(mb,page*2));
    const uint32_t n=193,dim=1024;int8_t*v=malloc((size_t)n*dim);float*scales=malloc(n*4);assert(v&&scales);
    for(uint32_t i=0;i<n;i++){
        uint64_t norm=0;for(uint32_t j=0;j<dim;j++){v[(size_t)i*dim+j]=(int8_t)(next_random() >> 24);int z=v[(size_t)i*dim+j];norm+=z*z;}
        scales[i]=1/sqrtf((float)norm);
    }
    /* Include exact duplicated representatives and deterministic tie handling. */
    memcpy(v+dim,v,dim);scales[1]=scales[0];
    Router*a=fission_route_graph_create(v,scales,n,dim,12,48),*b=fission_route_graph_create(v,scales,n,dim,12,48);assert(a&&b);
    for(uint32_t limit=64;limit<=n;limit=limit==64?n:n+1){
        graph_simd_disabled=1;assert(!fission_route_graph_add(a,limit));
        graph_simd_disabled=0;assert(!fission_route_graph_add(b,limit));same_graph(a,b);
    }
    Work*wa=fission_route_work_create(a),*wb=fission_route_work_create(b);assert(wa&&wb);
    for(int pass=0;pass<2;pass++){
        for(int qi=0;qi<80;qi++){
            int8_t query[1024];for(int j=0;j<1024;j++)query[j]=(int8_t)(next_random() >> 24);
            uint32_t ia[2],ib[2];float sa[2],sb[2];uint64_t da,db;
            graph_simd_disabled=1;assert(!fission_route_graph_query(a,wa,query,48,ia,sa,&da));
            graph_simd_disabled=0;assert(!fission_route_graph_query(b,wb,query,48,ib,sb,&db));
            assert(!memcmp(ia,ib,sizeof ia)&&!memcmp(sa,sb,sizeof sa)&&da==db);comparisons++;
        }
        for(uint32_t j=0;j<dim;j++)v[17*dim+j]=(int8_t)(next_random() >> 24);
        graph_simd_disabled=1;assert(!fission_route_graph_repair(a,17));
        graph_simd_disabled=0;assert(!fission_route_graph_repair(b,17));same_graph(a,b);
    }
    fission_route_work_free(wa);fission_route_work_free(wb);fission_route_graph_free(a);fission_route_graph_free(b);free(v);free(scales);
    printf("%u exact graph/SIMD comparisons; graph topology, repair, route IDs/scores/dot counts and guard pages passed; backend=%s\n",comparisons,fission_route_graph_backend());
}
