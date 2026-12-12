/* Experimental representative router. No collection or journal writes.
 * Geometric hierarchy + bounded best-first traversal. Vector bytes are borrowed.
 * Two implicit sequential links at layer zero keep every published node reachable.
 * This is a prototype, not the production ingestion/recovery path. */
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <math.h>
#include <stdio.h>
#if defined(__aarch64__)
#include <arm_neon.h>
#endif
#if defined(__x86_64__) && defined(__GNUC__)
/* Reuse the exact signed-byte kernels, including -128 and bounded tails.
 * This translation unit does not need the header's scoring/half helpers. */
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wunused-function"
#include "../../src/anchor_x86.inc"
#pragma GCC diagnostic pop
#endif
static int graph_simd_disabled;
__attribute__((constructor)) static void graph_simd_init(void){
    const char* value=getenv("FISSIONDB_DISABLE_GRAPH_SIMD");
    graph_simd_disabled=value&&*value&&strcmp(value,"0");
}
const char* fission_route_graph_backend(void){
    if(graph_simd_disabled)return "scalar";
#if defined(__x86_64__) && defined(__GNUC__)
    if(anchor_x86_use_avx512)return "avx512bw";
    if(__builtin_cpu_supports("avx2"))return "avx2";
#endif
#if defined(__aarch64__) && defined(__ARM_FEATURE_DOTPROD)
    return "neon-dotprod";
#else
    return "scalar";
#endif
}
#define NONE UINT32_MAX
#define MAX_LEVEL 8

typedef struct {float score;uint32_t id;} Hit;
typedef struct {uint32_t *visited,epoch;Hit *pending,*best;uint32_t capacity;uint64_t dots;} Work;
typedef struct {
    const int8_t *vectors;const float *scales;
    uint32_t capacity,count,degree,build_ef,entry,top;
    uint8_t *level;uint32_t *up,*low,*high;size_t high_count;
    Work *builder;
} Graph;
static int32_t dot(const int8_t*a,const int8_t*b,uint32_t d){
    uint32_t i=0;int32_t sum=0;
#if defined(__x86_64__) && defined(__GNUC__)
    if(!graph_simd_disabled){
        if(anchor_x86_use_avx512)return anchor_doti8_avx512(a,b,(int)d);
        if(__builtin_cpu_supports("avx2"))return anchor_doti8_avx2(a,b,(int)d);
    }
#endif
#if defined(__aarch64__) && defined(__ARM_FEATURE_DOTPROD)
    if(!graph_simd_disabled){
        int32x4_t acc=vdupq_n_s32(0);
        for(;i+16<=d;i+=16)acc=vdotq_s32(acc,vld1q_s8(a+i),vld1q_s8(b+i));
        sum=vaddvq_s32(acc);
    }
#endif
    for(;i<d;i++)sum+=(int32_t)a[i]*b[i];return sum;
}
/* Dimension is kept separate from graph capacity to permit arbitrary widths. */
typedef struct {Graph graph;uint32_t dim;} Router;
static uint64_t mix(uint64_t v){v+=UINT64_C(0x9e3779b97f4a7c15);v=(v^(v>>30))*UINT64_C(0xbf58476d1ce4e5b9);v=(v^(v>>27))*UINT64_C(0x94d049bb133111eb);return v^(v>>31);}
static int better(Hit a,Hit b){return a.score>b.score||(a.score==b.score&&a.id<b.id);}
static void heap_push(Hit*h,uint32_t*n,Hit v,int best_first){
    uint32_t i=(*n)++;
    while(i){uint32_t p=(i-1)/2;int up=best_first?better(v,h[p]):better(h[p],v);if(!up)break;h[i]=h[p];i=p;}h[i]=v;
}
static Hit heap_pop(Hit*h,uint32_t*n,int best_first){
    Hit out=h[0],v=h[--*n];uint32_t i=0;
    while(2*i+1<*n){uint32_t c=2*i+1;
        if(c+1<*n&&(best_first?better(h[c+1],h[c]):better(h[c],h[c+1])))c++;
        if(!(best_first?better(h[c],v):better(v,h[c])))break;
        h[i]=h[c];i=c;}
    if(*n)h[i]=v;return out;
}
static int compare(const void*a,const void*b){Hit x=*(const Hit*)a,y=*(const Hit*)b;return better(x,y)?-1:better(y,x)?1:0;}
static Work* work_new(uint32_t n){
    Work*w=calloc(1,sizeof(*w));if(!w)return NULL;w->capacity=n;
    w->visited=calloc(n,4);w->pending=malloc((size_t)n*sizeof(Hit));w->best=malloc((size_t)n*sizeof(Hit));
    if(!w->visited||!w->pending||!w->best){free(w->visited);free(w->pending);free(w->best);free(w);return NULL;}return w;
}
static void work_free(Work*w){if(w){free(w->visited);free(w->pending);free(w->best);free(w);}}
static uint32_t* links(Graph*g,uint32_t id,uint32_t layer){return layer?g->high+g->up[id]+(layer-1)*g->degree:g->low+(size_t)id*g->degree;}
static float score(Router*r,const int8_t*q,uint32_t id,Work*w){w->dots++;return dot(q,r->graph.vectors+(size_t)id*r->dim,r->dim)*r->graph.scales[id];}
static Hit greedy(Router*r,const int8_t*q,Hit at,uint32_t layer,Work*w){
    Graph*g=&r->graph;int changed=1;
    while(changed){changed=0;uint32_t*p=links(g,at.id,layer);
        for(uint32_t j=0;j<g->degree;j++){uint32_t id=p[j];if(id==NONE)break;
            Hit h={score(r,q,id,w),id};if(better(h,at)){at=h;changed=1;break;}}
    }return at;
}
static uint32_t layer_search(Router*r,const int8_t*q,Hit entry,uint32_t layer,uint32_t ef,Work*w){
    Graph*g=&r->graph;uint32_t hn=0,bn=0;
    if(++w->epoch==0){memset(w->visited,0,(size_t)w->capacity*4);w->epoch=1;}
    w->visited[entry.id]=w->epoch;heap_push(w->pending,&hn,entry,1);heap_push(w->best,&bn,entry,0);
    while(hn){Hit cur=heap_pop(w->pending,&hn,1);if(bn>=ef&&better(w->best[0],cur))break;
        uint32_t*p=links(g,cur.id,layer);
        for(uint32_t j=0;j<g->degree+(!layer?2:0);j++){
            uint32_t id=j<g->degree?p[j]:j==g->degree?(cur.id?cur.id-1:NONE):(cur.id+1<g->count?cur.id+1:NONE);
            if(id==NONE||w->visited[id]==w->epoch)continue;
            w->visited[id]=w->epoch;Hit h={score(r,q,id,w),id};
            if(bn<ef||better(h,w->best[0])){
                heap_push(w->pending,&hn,h,1);heap_push(w->best,&bn,h,0);if(bn>ef)heap_pop(w->best,&bn,0);
            }
        }
    }
    qsort(w->best,bn,sizeof(Hit),compare);return bn;
}
static float pair_score(Router*r,uint32_t a,uint32_t b,Work*w){return score(r,r->graph.vectors+(size_t)a*r->dim,b,w)*r->graph.scales[a];}
/* Diversify edges using exact cosine between representatives. Retain closest
 * omitted neighbors if the diversity rule cannot fill the bounded list. */
static uint32_t select_neighbors(Router*r,uint32_t owner,const Hit*candidates,uint32_t n,uint32_t*out,Work*w){
    uint32_t used=0;Graph*g=&r->graph;
    for(uint32_t i=0;i<n&&used<g->degree;i++){
        uint32_t id=candidates[i].id;if(id==owner)continue;int accept=1;
        float closeness=candidates[i].score*g->scales[owner];
        for(uint32_t j=0;j<used;j++)if(pair_score(r,id,out[j],w)>closeness){accept=0;break;}
        if(accept)out[used++]=id;
    }
    for(uint32_t i=0;i<n&&used<g->degree;i++){
        uint32_t id=candidates[i].id;if(id==owner)continue;int found=0;
        for(uint32_t j=0;j<used;j++)if(out[j]==id){found=1;break;}
        if(!found)out[used++]=id;
    }
    for(uint32_t i=used;i<g->degree;i++)out[i]=NONE;return used;
}
static void backlink(Router*r,uint32_t owner,uint32_t other,uint32_t layer,Work*w){
    Graph*g=&r->graph;uint32_t*p=links(g,owner,layer),n=0;
    for(;n<g->degree&&p[n]!=NONE;n++)if(p[n]==other)return;
    if(n<g->degree){p[n]=other;return;}
    Hit values[65];const int8_t*q=g->vectors+(size_t)owner*r->dim;
    for(uint32_t i=0;i<n;i++)values[i]=(Hit){score(r,q,p[i],w),p[i]};
    values[n++]=(Hit){score(r,q,other,w),other};qsort(values,n,sizeof(Hit),compare);
    select_neighbors(r,owner,values,n,p,w);
}
static int connect_node(Router*r,uint32_t id,int updating){
    Graph*g=&r->graph;Work*w=g->builder;
    if(!g->count){g->count=1;g->entry=id;g->top=g->level[id];return 0;}
    const int8_t*q=g->vectors+(size_t)id*r->dim;
    uint32_t entry=g->entry,old_top=g->top;
    if(entry==id){
        entry=NONE;old_top=0;
        for(uint32_t i=0;i<g->count;i++)if(i!=id&&(entry==NONE||g->level[i]>old_top)){
            entry=i;old_top=g->level[i];
        }
    }
    if(entry>=g->count)return 0;
    Hit at={score(r,q,entry,w),entry};
    for(uint32_t level=old_top;level>g->level[id];level--)at=greedy(r,q,at,level,w);
    uint32_t highest=g->level[id]<old_top?g->level[id]:old_top;
    for(int level=(int)highest;level>=0;level--){
        uint32_t n=layer_search(r,q,at,(uint32_t)level,g->build_ef,w);
        uint32_t chosen[64];uint32_t used=select_neighbors(r,id,w->best,n,chosen,w);
        memcpy(links(g,id,(uint32_t)level),chosen,(size_t)g->degree*4);
        for(uint32_t j=0;j<used;j++)backlink(r,chosen[j],id,(uint32_t)level,w);
        if(n)at=w->best[0];
    }
    if(!updating)g->count++;
    if(g->level[id]>old_top){g->entry=id;g->top=g->level[id];}return 0;
}

void* fission_route_graph_create(const int8_t*v,const float*scales,uint32_t n,uint32_t dim,uint32_t degree,uint32_t ef){
    if(!v||!scales||n<2||dim<1||dim>2048||degree<4||degree>64||ef<degree||ef>4096)return NULL;
    Router*r=calloc(1,sizeof(*r));if(!r)return NULL;Graph*g=&r->graph;
    r->dim=dim;g->vectors=v;g->scales=scales;g->capacity=n;g->degree=degree;g->build_ef=ef;
    g->level=malloc(n);g->up=malloc((size_t)n*4);g->low=malloc((size_t)n*degree*4);g->builder=work_new(n);
    if(!g->level||!g->up||!g->low||!g->builder)goto fail;
    for(uint32_t i=0;i<n;i++){uint64_t h=mix((uint64_t)i+191);uint8_t level=0;
        while(!(h&15)&&level<MAX_LEVEL){level++;h>>=4;}
        g->level[i]=level;g->up[i]=(uint32_t)g->high_count;g->high_count+=(size_t)level*degree;
    }
    if(g->high_count>UINT32_MAX)goto fail;
    g->high=malloc((g->high_count?g->high_count:1)*4);if(!g->high)goto fail;
    memset(g->low,255,(size_t)n*degree*4);memset(g->high,255,g->high_count*4);return r;
fail:free(g->level);free(g->up);free(g->low);work_free(g->builder);free(g->high);free(r);return NULL;
}
void fission_route_graph_free(void*ptr){Router*r=ptr;if(!r)return;Graph*g=&r->graph;free(g->level);free(g->up);free(g->low);free(g->high);work_free(g->builder);free(r);}
void* fission_route_work_create(void*ptr){return ptr?work_new(((Router*)ptr)->graph.capacity):NULL;}
void fission_route_work_free(void*p){work_free(p);}
int fission_route_graph_add(void*ptr,uint32_t count){
    Router*r=ptr;if(!r||count>r->graph.capacity||count<r->graph.count)return -1;
    while(r->graph.count<count)if(connect_node(r,r->graph.count,0))return -1;return 0;
}
int fission_route_graph_repair(void*ptr,uint32_t id){Router*r=ptr;if(!r||id>=r->graph.count)return -1;return connect_node(r,id,1);}
int fission_route_graph_query(void*ptr,void*scratch,const int8_t*q,uint32_t ef,uint32_t*out,float*scores,uint64_t*dots){
    Router*r=ptr;Work*w=scratch;if(!r||!w||!q||!out||!scores||!dots||ef<2||ef>w->capacity||!r->graph.count)return -1;
    Graph*g=&r->graph;w->dots=0;Hit at={score(r,q,g->entry,w),g->entry};
    for(uint32_t layer=g->top;layer>0;layer--)at=greedy(r,q,at,layer,w);
    uint32_t n=layer_search(r,q,at,0,ef,w);
    if(n<2)return -1;
    for(int i=0;i<2;i++){out[i]=w->best[i].id;scores[i]=w->best[i].score;}*dots=w->dots;return 0;
}
int fission_route_graph_exact(void*ptr,const int8_t*q,uint32_t*out,float*scores){
    Router*r=ptr;if(!r||!q||!out||!scores||r->graph.count<2)return -1;
    Hit best[2]={{-INFINITY,0},{-INFINITY,1}};
    for(uint32_t i=0;i<r->graph.count;i++){
        Hit h={dot(q,r->graph.vectors+(size_t)i*r->dim,r->dim)*r->graph.scales[i],i};
        if(better(h,best[1])){if(better(h,best[0])){best[1]=best[0];best[0]=h;}else best[1]=h;}
    }
    for(int i=0;i<2;i++){out[i]=best[i].id;scores[i]=best[i].score;}return 0;
}
uint64_t fission_route_graph_bytes(void*ptr){
    Router*r=ptr;if(!r)return 0;Graph*g=&r->graph;
    return sizeof(*r)+(uint64_t)g->capacity*(5+4*g->degree)+4*g->high_count;
}
uint64_t fission_route_work_bytes(void*ptr){Work*w=ptr;return w?sizeof(*w)+(uint64_t)w->capacity*(4+2*sizeof(Hit)):0;}

uint64_t fission_route_builder_bytes(void*ptr){return ptr?fission_route_work_bytes(((Router*)ptr)->graph.builder):0;}
