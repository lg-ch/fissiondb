/* Research-only immutable page graph. Original live index is read-only.
 * Existing 512-bit residuals and their cell IDs are retained verbatim.
 * 8KiB pages: header + <=64 original 84-byte records + <=36 inline links.
 * Link descriptors use the destination cell and the same residual scorer as records.
 */
#include "../../src/anchor.c"
#include "../ingest_graph/router.c"
#include <sys/file.h>
#include <assert.h>

#define PG_SIZE 8192u
#define PG_CAP 64u
#define PG_EDGES 36u
#define PG_CD 512u
#define PG_MAGIC UINT64_C(0x314750444e4f4953)
typedef struct {uint32_t head,tail,count;} PgCell;
typedef struct {uint32_t cell,count,degree,reserved;uint64_t checksum,reserved2;} PgHead;
typedef struct {uint32_t page,cell;uint16_t beta,gain;uint8_t code[64];} PgEdge;
typedef struct {uint64_t magic,K,P,D,input,N,seed,version;} PgMeta;
typedef struct {float s;uint32_t at;} PgMember;
typedef struct {uint32_t id;uint64_t offset;float score;} PgCandidate;
typedef struct {
    double total_ms,route_ms,read_ms,score_ms,rerank_ms;
    uint64_t pages,bytes,scored,rerank_reads,rerank_bytes,rounds,neighbors,owned_bytes;
} PgStats;
_Static_assert(sizeof(PgHead)==32 && sizeof(PgEdge)==76,"page structs");
_Static_assert(32+PG_CAP*84+PG_EDGES*76<=PG_SIZE,"page overflow");
static int pg_read(int fd,void*p,size_t n,uint64_t off){
    while(n){ssize_t z=pread(fd,p,n,off);if(z<0&&errno==EINTR)continue;if(z<=0)return -1;p=(char*)p+z;n-=z;off+=z;}return 0;
}
static int pg_write(int fd,const void*p,size_t n,uint64_t off){
    while(n){ssize_t z=pwrite(fd,p,n,off);if(z<0&&errno==EINTR)continue;if(z<=0)return -1;p=(const char*)p+z;n-=z;off+=z;}return 0;
}
static uint32_t pg_u32(const void*p){uint32_t v;memcpy(&v,p,4);return v;}
static uint64_t pg_u64(const void*p){uint64_t v;memcpy(&v,p,8);return v;}
static int pg_cmp(const void*a,const void*b){const PgMember*x=a,*y=b;return x->s>y->s?-1:x->s<y->s?1:(x->at>y->at)-(x->at<y->at);}
static uint32_t pg_leaf_count(uint32_t n){return n<=PG_CAP?1:pg_leaf_count(n/2)+pg_leaf_count(n-n/2);}
void pg_decode_proxy(const float*ar,const uint8_t*code,float*out){
    uint16_t b,g;memcpy(&b,code,2);memcpy(&g,code+2,2);float gain=h2f(g),projection=0;
    for(int d=0;d<512;d++)projection+=ar[d]*(((code[4+d/8]>>(d%8))&1)?1:-1);
    float beta=h2f(b)-gain*projection;
    for(int d=0;d<1024;d++)out[d]=beta*ar[d]+(d<512?gain*(((code[4+d/8]>>(d%8))&1)?1:-1):0);
}
static void pg_encode_proxy(const float*v,const float*ar,PgEdge*e){
    float norm=sqrtf(dotf(v,v,1024)),unit[1024],res[1024],n2=0,l1=0;
    for(int d=0;d<1024;d++)unit[d]=v[d]/fmaxf(norm,1e-20f);float beta=dotf(unit,ar,1024);memset(e->code,0,64);
    for(int d=0;d<1024;d++){res[d]=unit[d]-beta*ar[d];n2+=res[d]*res[d];if(d<512){l1+=fabsf(res[d]);if(res[d]>=0)e->code[d/8]|=1u<<(d%8);}}
    _Float16 b=beta,g=n2/fmaxf(l1,1e-20f);memcpy(&e->beta,&b,2);memcpy(&e->gain,&g,2);
}
typedef struct {int fd;uint32_t cell,next;const uint8_t*records;const float*decoded;int8_t*centers;float*scales;uint32_t*docpages;uint64_t N;int error;} PgSplit;
static void pg_partition(PgSplit*b,uint32_t*ids,uint32_t n){
    if(n>PG_CAP){
        uint64_t rng=mix(((uint64_t)b->cell<<32)+ids[0]+n);float far=-1;uint32_t ia=0,ib=1;
        for(int t=0;t<16;t++){uint32_t a=(rng=mix(rng))%n,c=(rng=mix(rng))%n;float dist=0;
            for(int d=0;d<1024;d++){float v=b->decoded[(size_t)ids[a]*1024+d]-b->decoded[(size_t)ids[c]*1024+d];dist+=v*v;}
            if(dist>far){far=dist;ia=a;ib=c;}}
        float normal[1024];for(int d=0;d<1024;d++)normal[d]=b->decoded[(size_t)ids[ia]*1024+d]-b->decoded[(size_t)ids[ib]*1024+d];
        PgMember*order=malloc(n*sizeof(*order));if(!order){b->error=1;return;}
        for(uint32_t i=0;i<n;i++)order[i]=(PgMember){dotf(normal,b->decoded+(size_t)ids[i]*1024,1024),ids[i]};
        qsort(order,n,sizeof(*order),pg_cmp);for(uint32_t i=0;i<n;i++)ids[i]=order[i].at;free(order);
        pg_partition(b,ids,n/2);pg_partition(b,ids+n/2,n-n/2);return;
    }
    uint32_t page=b->next++;uint8_t data[PG_SIZE]={0};PgHead*h=(PgHead*)data;h->cell=b->cell;h->count=n;
    float mean[1024]={0},mx=0,norm=0;
    for(uint32_t i=0;i<n;i++){
        const uint8_t*r=b->records+(size_t)ids[i]*84;memcpy(data+32+i*84,r,84);uint32_t id=pg_u32(r);
        if(id>=b->N){b->error=1;return;}uint32_t none=NONE;
        if(!__atomic_compare_exchange_n(b->docpages+2*(size_t)id,&none,page,0,__ATOMIC_SEQ_CST,__ATOMIC_SEQ_CST)){
            none=NONE;if(!__atomic_compare_exchange_n(b->docpages+2*(size_t)id+1,&none,page,0,__ATOMIC_SEQ_CST,__ATOMIC_SEQ_CST)){b->error=1;return;}}
        for(int d=0;d<1024;d++)mean[d]+=b->decoded[(size_t)ids[i]*1024+d];
    }
    for(int d=0;d<1024;d++)mx=fmaxf(mx,fabsf(mean[d]));
    for(int d=0;d<1024;d++){int v=lrintf(mean[d]*127/fmaxf(mx,1e-20f));b->centers[(size_t)page*1024+d]=v;norm+=v*v;}
    b->scales[page]=1/sqrtf(fmaxf(norm,1));if(pg_write(b->fd,data,PG_SIZE,(uint64_t)page*PG_SIZE))b->error=1;
}

/* Build returns nonzero on corruption. The only writes are into new output files. */
int pg_build(const char*state_path,const char*codes_path,const char*out,uint32_t input,uint64_t seed,int threads){
    int sf=open(state_path,O_RDONLY),cf=open(codes_path,O_RDONLY);struct stat st;if(sf<0||cf<0||fstat(sf,&st))return -1;
    uint8_t*state=malloc(st.st_size);if(!state||pg_read(sf,state,st.st_size,0))return -2;close(sf);
    uint64_t*h=(uint64_t*)state;uint32_t D=h[8],K=h[11];uint64_t N=h[15];
    if(h[1]!=2||D!=1024||input>1024||XXH64(state,st.st_size-8,0)!=pg_u64(state+st.st_size-8))return -3;
    PgCell*cells=(PgCell*)(state+128);int8_t*anchors=(int8_t*)(cells+K);
    uint32_t*ranges=calloc(K+1,4);if(!ranges)return -4;
    for(uint32_t k=0;k<K;k++)ranges[k+1]=ranges[k]+pg_leaf_count(cells[k].count);uint32_t P=ranges[K];
    int8_t*centers=malloc((size_t)P*1024);float*scales=malloc((size_t)P*4);uint32_t*docpages=malloc(N*8);uint32_t*seeds=malloc(K*4);
    if(!centers||!scales||!docpages||!seeds)return -5;memset(docpages,255,N*8);
    char path[4096];snprintf(path,sizeof(path),"%s/pages.bin",out);int fd=open(path,O_RDWR|O_CREAT|O_EXCL,0600);if(fd<0)return -6;
    if(ftruncate(fd,(uint64_t)P*PG_SIZE))return -7;int8_t signs[1024];make_signs(signs,D,seed ^ 0x51CA);int error=0;
    fprintf(stderr,"pages=%u cells=%u records=%llu\n",P,K,(unsigned long long)N);fflush(stderr);
    #pragma omp parallel for num_threads(threads) schedule(dynamic,8) reduction(|:error)
    for(uint32_t k=0;k<K;k++){
        uint32_t n=cells[k].count;uint8_t*records=malloc((size_t)n*84);float*decoded=malloc((size_t)n*1024*4);uint32_t*ids=malloc(n*4);
        if(!records||!decoded||!ids){error=1;free(records);free(decoded);free(ids);continue;}
        float a[1024],ar[1024],norm=0;for(uint32_t d=0;d<D;d++){a[d]=anchors[(size_t)k*D+d];norm+=a[d]*a[d];}
        for(uint32_t d=0;d<D;d++)a[d]/=sqrtf(norm);rot_seeded(a,ar,signs,D);
        if(pg_read(cf,records,(size_t)n*84,(uint64_t)cells[k].head*512*84)){error=1;free(records);free(decoded);free(ids);continue;}
        for(uint32_t i=0;i<n;i++){const uint8_t*r=records+(size_t)i*84;ids[i]=i;
            if(XXH32(r,80,k)!=pg_u32(r+80)){error=1;break;}
            pg_decode_proxy(ar,r+12,decoded+(size_t)i*1024);
        }
        PgSplit sp={fd,k,ranges[k],records,decoded,centers,scales,docpages,N,0};pg_partition(&sp,ids,n);
        if(sp.error||sp.next!=ranges[k+1])error=1;
        float best=-INFINITY;seeds[k]=ranges[k];for(uint32_t p=ranges[k];p<ranges[k+1];p++){
            float s=0;for(int d=0;d<1024;d++)s+=centers[(size_t)p*1024+d]*ar[d];s*=scales[p];if(s>best){best=s;seeds[k]=p;}}
        free(records);free(decoded);free(ids);
    }
    if(error)return -8;for(uint64_t i=0;i<N*2;i++)if(docpages[i]==NONE)return -9;
    fsync(fd);posix_fadvise(cf,0,0,POSIX_FADV_DONTNEED);close(cf);
    fprintf(stderr,"pages partitioned; building proximity graph\n");fflush(stderr);
    Router*r=fission_route_graph_create(centers,scales,P,1024,24,128);if(!r)return -10;
    for(uint32_t end=4096;end<P+4096;end+=4096){if(fission_route_graph_add(r,end<P?end:P))return -11;if(end%32768==0){fprintf(stderr,"graph %u/%u\n",end,P);fflush(stderr);}}
    PgEdge*descs=malloc((size_t)P*sizeof(*descs));if(!descs)return -12;
    #pragma omp parallel for num_threads(threads) schedule(dynamic,8)
    for(uint32_t k=0;k<K;k++){
        float a[1024],ar[1024],norm=0;for(int d=0;d<1024;d++){a[d]=anchors[(size_t)k*1024+d];norm+=a[d]*a[d];}
        for(int d=0;d<1024;d++)a[d]/=sqrtf(norm);rot_seeded(a,ar,signs,1024);
        for(uint32_t p=ranges[k];p<ranges[k+1];p++){float v[1024];for(int d=0;d<1024;d++)v[d]=centers[(size_t)p*1024+d];descs[p].page=p;descs[p].cell=k;pg_encode_proxy(v,ar,descs+p);}
    }
    #pragma omp parallel for num_threads(threads) schedule(dynamic,64) reduction(|:error)
    for(uint32_t p=0;p<P;p++){
        uint8_t data[PG_SIZE];if(pg_read(fd,data,PG_SIZE,(uint64_t)p*PG_SIZE)){error=1;continue;}PgHead*h=(PgHead*)data;
        uint32_t targets[32],nn=0,bridges[64],freq[64],bn=0;
        for(uint32_t j=0;j<h->count;j++){uint32_t id=pg_u32(data+32+j*84);uint32_t other=docpages[2*(size_t)id]==p?docpages[2*(size_t)id+1]:docpages[2*(size_t)id];
            uint32_t x=0;while(x<bn&&bridges[x]!=other)x++;if(x==bn){bridges[bn]=other;freq[bn++]=0;}freq[x]++;}
        /* Six actual-document bridge links, 24 proximity links, two reachability links. */
        for(uint32_t j=0;j<6&&j<bn;j++){uint32_t best=j;for(uint32_t x=j+1;x<bn;x++)if(freq[x]>freq[best])best=x;
            uint32_t t=bridges[j];bridges[j]=bridges[best];bridges[best]=t;t=freq[j];freq[j]=freq[best];freq[best]=t;targets[nn++]=bridges[j];}
        if(p)targets[nn++]=p-1;if(p+1<P)targets[nn++]=p+1;
        uint32_t*neighbors=links(&r->graph,p,0);
        for(uint32_t j=0;j<24&&nn<32;j++){uint32_t v=neighbors[j];if(v==NONE)continue;int found=0;for(uint32_t i=0;i<nn;i++)if(targets[i]==v)found=1;if(!found)targets[nn++]=v;}
        PgEdge*edges=(PgEdge*)(data+32+PG_CAP*84);h->degree=nn;
        for(uint32_t i=0;i<nn;i++)edges[i]=descs[targets[i]];
        h->checksum=0;h->checksum=XXH64(data,PG_SIZE,0);if(pg_write(fd,data,PG_SIZE,(uint64_t)p*PG_SIZE))error=1;
    }
    fsync(fd);close(fd);if(error)return -13;
    snprintf(path,sizeof(path),"%s/meta.bin",out);fd=open(path,O_WRONLY|O_CREAT|O_EXCL,0600);if(fd<0)return -14;
    PgMeta meta={PG_MAGIC,K,P,D,input,N,seed,4};uint64_t off=0;
    #define PG_SAVE(ptr,bytes) do{if(pg_write(fd,ptr,bytes,off))return -15;off+=(bytes);}while(0)
    PG_SAVE(&meta,sizeof(meta));PG_SAVE(anchors,(size_t)K*D);PG_SAVE(seeds,(size_t)K*4);PG_SAVE(ranges,(size_t)(K+1)*4);
    fsync(fd);close(fd);fission_route_graph_free(r);free(descs);free(state);free(ranges);free(centers);free(scales);free(docpages);free(seeds);return 0;
}

typedef struct {uint32_t cell,epoch;float qa,scale;int sum;int8_t weights[512];} PgScoreCache;
typedef struct {
    PgMeta m;int fd,log;int8_t*anchors,*signs;uint32_t*seeds,*ranges,*seen,*position,epoch;
    float*scales;PgScoreCache cache[1024];Hit*frontier;uint8_t*io;struct io_uring ring;
    uint64_t owned;
    uint32_t truth[10];int truth_enabled;
    uint64_t diagnostics[5];
} PgIndex;
void*pg_open(const char*out,const char*log){
    PgIndex*x=calloc(1,sizeof(*x));if(!x)return NULL;char path[4096];snprintf(path,sizeof(path),"%s/meta.bin",out);
    int fd=open(path,O_RDONLY);if(fd<0||pg_read(fd,&x->m,sizeof(x->m),0))return NULL;PgMeta*m=&x->m;
    if(m->magic!=PG_MAGIC||m->version!=4||m->D!=1024||m->P>=UINT32_MAX||m->K>=UINT32_MAX)return NULL;
    x->anchors=malloc(m->K*m->input);x->signs=malloc(m->D);x->seeds=malloc(m->K*4);x->ranges=malloc((m->K+1)*4);
    x->scales=malloc(m->K*4);x->seen=calloc(m->P,4);x->position=malloc(m->P*4);x->frontier=malloc(m->P*sizeof(Hit));
    if(!x->anchors||!x->signs||!x->seeds||!x->ranges||!x->scales||!x->seen||!x->position||!x->frontier||posix_memalign((void**)&x->io,4096,64*PG_SIZE))return NULL;
    uint64_t off=sizeof(*m);for(uint32_t k=0;k<m->K;k++)if(pg_read(fd,x->anchors+(size_t)k*m->input,m->input,off+(size_t)k*m->D))return NULL;
    if(pg_read(fd,x->seeds,m->K*4,off+m->K*m->D)||pg_read(fd,x->ranges,(m->K+1)*4,off+m->K*m->D+m->K*4))return NULL;close(fd);
    make_signs(x->signs,m->D,m->seed ^ 0x51CA);
    for(uint32_t k=0;k<m->K;k++){double norm=0;for(uint32_t d=0;d<m->input;d++)norm+=(int)x->anchors[k*m->input+d]*(int)x->anchors[k*m->input+d];x->scales[k]=1/sqrt(norm);}
    snprintf(path,sizeof(path),"%s/pages.bin",out);x->fd=open(path,O_RDONLY|O_DIRECT);x->log=open(log,O_RDONLY|O_DIRECT);
    if(x->fd<0||x->log<0||io_uring_queue_init(64,&x->ring,0))return NULL;
    x->owned=sizeof(*x)+m->K*(m->input+12)+m->P*(8+sizeof(Hit))+64*PG_SIZE+m->D+4;return x;
}
void pg_close(void*ptr){PgIndex*x=ptr;if(!x)return;io_uring_queue_exit(&x->ring);close(x->fd);close(x->log);free(x->anchors);free(x->signs);free(x->seeds);free(x->ranges);free(x->seen);free(x->position);free(x->frontier);free(x->scales);free(x->io);free(x);}
/* Optional diagnostics, separate from latency runs. NULL disables all counting.
 * IDs are copied, so the caller need not retain its truth buffer. Masks use the
 * caller's ten GT positions; retained means selected for exact rerank, not merely
 * present in the approximate heap. Cache collisions count replacements of a
 * different cell already computed during this same query (not cold misses).
 * out: [visited GT mask, retained GT mask, cache hits, misses, collisions]. */
void pg_set_truth(void*ptr,const uint32_t*ids10){
    PgIndex*x=ptr;if(!x)return;x->truth_enabled=ids10!=NULL;
    if(ids10)memcpy(x->truth,ids10,sizeof(x->truth));
    memset(x->diagnostics,0,sizeof(x->diagnostics));
}
void pg_diagnostics(void*ptr,uint64_t out[5]){
    if(!out)return;if(ptr)memcpy(out,((PgIndex*)ptr)->diagnostics,5*sizeof(*out));else memset(out,0,5*sizeof(*out));
}
static uint64_t pg_truth_mask(const PgIndex*x,uint32_t id){
    uint64_t mask=0;for(uint32_t j=0;j<10;j++)if(id==x->truth[j])mask|=UINT64_C(1)<<j;return mask;
}
static void pg_pending(PgIndex*x,uint32_t*n,Hit v){
    if(x->seen[v.id]==(x->epoch|0x80000000u))return;
    uint32_t i;
    if(x->seen[v.id]==x->epoch){i=x->position[v.id];if(!better(v,x->frontier[i]))return;}
    else {i=(*n)++;x->seen[v.id]=x->epoch;}
    while(i){uint32_t p=(i-1)/2;if(!better(v,x->frontier[p]))break;x->frontier[i]=x->frontier[p];x->position[x->frontier[i].id]=i;i=p;}
    x->frontier[i]=v;x->position[v.id]=i;
}
static Hit pg_next(PgIndex*x,uint32_t*n){
    Hit out=x->frontier[0],v=x->frontier[--*n];uint32_t i=0;
    while(2*i+1<*n){uint32_t c=2*i+1;if(c+1<*n&&better(x->frontier[c+1],x->frontier[c]))c++;
        if(!better(x->frontier[c],v))break;x->frontier[i]=x->frontier[c];x->position[x->frontier[i].id]=i;i=c;}
    if(*n){x->frontier[i]=v;x->position[v.id]=i;}x->seen[out.id]=x->epoch|0x80000000u;return out;
}
static int pg_batch(PgIndex*x,int fd,const uint64_t*offset,const uint32_t*length,const uint32_t*minimum,int n){
    for(int i=0;i<n;i++){struct io_uring_sqe*s=io_uring_get_sqe(&x->ring);if(!s)return -1;io_uring_prep_read(s,fd,x->io+i*PG_SIZE,length[i],offset[i]);io_uring_sqe_set_data64(s,i);}
    if(io_uring_submit(&x->ring)!=n)return -2;int error=0;
    for(int i=0;i<n;i++){struct io_uring_cqe*c;if(io_uring_wait_cqe(&x->ring,&c))return -3;uint32_t at=io_uring_cqe_get_data64(c);if(at>=(uint32_t)n||c->res<(int)(minimum?minimum[at]:length[at]))error=1;io_uring_cqe_seen(&x->ring,c);}return error?-4:0;
}
static int pg_cand_cmp(const void*a,const void*b){const PgCandidate*x=a,*y=b;return x->score>y->score?-1:x->score<y->score?1:(x->id>y->id)-(x->id<y->id);}
static void pg_offer(PgCandidate*h,uint32_t*n,uint32_t cap,PgCandidate v){
    uint32_t i;if(*n<cap){i=(*n)++;while(i&&h[(i-1)/2].score>v.score){h[i]=h[(i-1)/2];i=(i-1)/2;}h[i]=v;return;}
    if(v.score<=h[0].score)return;i=0;while(2*i+1<cap){uint32_t c=2*i+1;if(c+1<cap&&h[c+1].score<h[c].score)c++;if(h[c].score>=v.score)break;h[i]=h[c];i=c;}h[i]=v;
}
static PgScoreCache*pg_weights(PgIndex*x,uint32_t k,const float*qn,const float*qr){
    PgScoreCache*c=x->cache+(k%1024);
    if(c->epoch!=x->epoch||c->cell!=k){
        if(x->truth_enabled){x->diagnostics[3]++;if(c->epoch==x->epoch&&c->cell!=k)x->diagnostics[4]++;}
        float a[1024]={0},ar[1024],weights[512],mx=0;
        for(uint32_t d=0;d<x->m.input;d++)a[d]=x->anchors[(size_t)k*x->m.input+d]*x->scales[k];
        rot_seeded(a,ar,x->signs,1024);c->qa=dotf(qn,a,1024);
        for(int d=0;d<512;d++){weights[d]=qr[d]-c->qa*ar[d];mx=fmaxf(mx,fabsf(weights[d]));}
        c->scale=mx/127;c->sum=0;
        for(int d=0;d<512;d++){int v=lrintf(weights[d]*127/(mx+1e-9f));c->sum+=v;c->weights[(d%8)*64+d/8]=v;}
        c->cell=k;c->epoch=x->epoch;
    }else if(x->truth_enabled)x->diagnostics[2]++;
    return c;
}
int pg_query(void*ptr,const float*q,uint32_t budget,uint32_t seed_count,uint32_t beam,uint32_t rr,uint32_t*out,float*values,PgStats*st){
    PgIndex*x=ptr;if(x)memset(x->diagnostics,0,sizeof(x->diagnostics));
    if(!x||!q||!st||!budget||!rr||beam<1||beam>64||seed_count<1||seed_count>x->m.K)return -1;
    memset(st,0,sizeof(*st));double began=now_ms();uint32_t D=x->m.D,K=x->m.K;
    float qn[1024]={0},qr[1024],norm=0,mx=0;int8_t q8[1024];
    for(uint32_t d=0;d<x->m.input;d++)norm+=q[d]*q[d];if(norm<=0)return -2;
    for(uint32_t d=0;d<D;d++){qn[d]=d<x->m.input?q[d]/sqrtf(norm):0;mx=fmaxf(mx,fabsf(qn[d]));}
    float qscale=mx/127;for(uint32_t d=0;d<D;d++)q8[d]=lrintf(qn[d]*127/(mx+1e-9f));rot_seeded(qn,qr,x->signs,D);
    Hit*seed=malloc(seed_count*sizeof(Hit));PgCandidate*hits=malloc(rr*2*sizeof(*hits));uint32_t sn=0,hn=0,fn=0;
    if(!seed||!hits){free(seed);free(hits);return -3;}
    for(uint32_t k=0;k<K;k++){Hit h={doti8(q8,x->anchors+(size_t)k*x->m.input,x->m.input)*x->scales[k]*qscale,k};if(sn<seed_count)heap_push(seed,&sn,h,0);else if(better(h,seed[0])){heap_pop(seed,&sn,0);heap_push(seed,&sn,h,0);}}
    if(++x->epoch>=0x80000000u){memset(x->seen,0,x->m.P*4);memset(x->cache,0,sizeof(x->cache));x->epoch=1;}
    for(uint32_t i=0;i<sn;i++)pg_pending(x,&fn,(Hit){seed[i].score,x->seeds[seed[i].id]});free(seed);
    st->route_ms=now_ms()-began;uint64_t offsets[64];uint32_t sizes[64];
    while(fn&&st->pages<budget){int n=0;while(fn&&n<(int)beam&&st->pages+(uint32_t)n<budget){Hit h=pg_next(x,&fn);offsets[n]=(uint64_t)h.id*PG_SIZE;sizes[n]=PG_SIZE;n++;}
        double t=now_ms();if(pg_batch(x,x->fd,offsets,sizes,NULL,n)){free(hits);return -4;}st->read_ms+=now_ms()-t;st->pages+=n;st->bytes+=(uint64_t)n*PG_SIZE;st->rounds++;t=now_ms();
        for(int j=0;j<n;j++){
            uint8_t*data=x->io+j*PG_SIZE;PgHead*h=(PgHead*)data;uint64_t crc=h->checksum;h->checksum=0;
            if(crc!=XXH64(data,PG_SIZE,0)||h->cell>=K||h->count>64||h->degree>PG_EDGES){free(hits);return -5;}
            if(x->truth_enabled)for(uint32_t i=0;i<h->count;i++)x->diagnostics[0]|=pg_truth_mask(x,pg_u32(data+32+i*84));
            PgScoreCache*cache=pg_weights(x,h->cell,qn,qr);
            for(uint32_t i=0;i<h->count;i++){uint8_t*r=data+32+i*84;uint16_t b,g;memcpy(&b,r+12,2);memcpy(&g,r+14,2);
                int s=2*score_tq1(r+16,cache->weights,64,512)-cache->sum;float score=s*cache->scale*h2f(g)+h2f(b)*cache->qa;
                pg_offer(hits,&hn,rr*2,(PgCandidate){pg_u32(r),pg_u64(r+4),score});}
            st->scored+=h->count;PgEdge*edges=(PgEdge*)(data+32+64*84);
            for(uint32_t i=0;i<h->degree;i++){PgEdge*e=edges+i;if(e->page>=x->m.P||e->cell>=K){free(hits);return -6;}if(x->seen[e->page]==(x->epoch|0x80000000u))continue;
                PgScoreCache*c=pg_weights(x,e->cell,qn,qr);
                float score=(2*score_tq1(e->code,c->weights,64,512)-c->sum)*c->scale*h2f(e->gain)+h2f(e->beta)*c->qa;
                pg_pending(x,&fn,(Hit){score,e->page});st->neighbors++;}
        }st->score_ms+=now_ms()-t;
    }
    qsort(hits,hn,sizeof(*hits),pg_cand_cmp);uint32_t selected[rr],used=0;
    for(uint32_t i=0;i<hn&&used<rr;i++){int duplicate=0;for(uint32_t j=0;j<used;j++)if(hits[selected[j]].id==hits[i].id){duplicate=1;break;}if(!duplicate)selected[used++]=i;}
    if(x->truth_enabled)for(uint32_t i=0;i<used;i++)x->diagnostics[1]|=pg_truth_mask(x,hits[selected[i]].id);
    double t=now_ms();Hit final[10];uint32_t finaln=0;
    for(uint32_t first=0;first<used;first+=64){uint32_t count=used-first;if(count>64)count=64;
        uint32_t minimum[64];for(uint32_t j=0;j<count;j++){uint64_t at=hits[selected[first+j]].offset+80;offsets[j]=at&~UINT64_C(4095);minimum[j]=at-offsets[j]+D*4;sizes[j]=(minimum[j]+4095)&~4095u;}
        if(pg_batch(x,x->log,offsets,sizes,minimum,count)){free(hits);return -7;}
        for(uint32_t j=0;j<count;j++){PgCandidate*c=hits+selected[first+j];uint64_t at=c->offset+80;float score=dotf(qn,(float*)(x->io+j*PG_SIZE+at-offsets[j]),D);
            Hit v={score,c->id};if(finaln<10)heap_push(final,&finaln,v,0);else if(better(v,final[0])){heap_pop(final,&finaln,0);heap_push(final,&finaln,v,0);}st->rerank_bytes+=sizes[j];}
        st->rerank_reads+=count;
    }
    qsort(final,finaln,sizeof(Hit),compare);for(uint32_t i=0;i<finaln;i++){out[i]=final[i].id;values[i]=final[i].score;}free(hits);
    st->rerank_ms=now_ms()-t;st->total_ms=now_ms()-began;st->owned_bytes=x->owned+rr*2*sizeof(PgCandidate);return finaln;
}

/* Retired format-2/3 experiment: its uncorrected witness geometry is invalid
 * for navigation. Never reinterpret its files as format 4. */
int pg_portals(const char*input,const char*output){(void)input;(void)output;return -1;}

extern AnchorLive*pg_ro_live_open(const char*,uint32_t,const AnchorFissionOps*);
extern void pg_ro_live_free(AnchorLive*);
extern void pg_ro_live_evict(AnchorLive*);
typedef struct {AnchorIndex idx;AnchorQuery q;AnchorLive*l;AnchorLiveIO io;struct io_uring ring;int ok;} PgReference;
void*pg_reference_open(const char*source,uint32_t input,uint64_t seed){
    PgReference*r=calloc(1,sizeof(*r));if(!r)return NULL;
    r->idx.meta.dim=1024;r->idx.meta.input_dim=input;r->idx.residual_bits=1;r->idx.residual_cdim=512;
    r->idx.sgn=malloc(1024);r->q.index=&r->idx;r->q.qn=malloc(1024*4);r->q.qr=malloc(1024*4);r->q.vf=malloc(1024*4);r->q.c8=malloc(1024);
    if(!r->idx.sgn||!r->q.qn||!r->q.qr||!r->q.vf||!r->q.c8)return NULL;make_signs(r->idx.sgn,1024,seed ^ 0x51CA);
    AnchorFissionOps ops={doti8,NULL,NULL,input};r->l=pg_ro_live_open(source,input,&ops);if(!r->l)return NULL;
    r->io.capacity=8*1024*1024;r->io.width=64;r->io.overlap=1;r->io.direct=1;
    if(posix_memalign((void**)&r->io.buffer[0],4096,r->io.capacity)||posix_memalign((void**)&r->io.buffer[1],4096,r->io.capacity)||io_uring_queue_init(64,&r->ring,0))return NULL;
    r->ok=1;r->io.ring=&r->ring;r->io.ring_ok=&r->ok;return r;
}
int pg_reference_query(void*ptr,const float*q,uint32_t probes,uint32_t rr,uint32_t*out,float*values,PgStats*st){
    PgReference*r=ptr;if(!r||!q||!rr)return -1;pg_ro_live_evict(r->l);double t=now_ms();memset(st,0,sizeof(*st));
    float norm=0;for(int d=0;d<r->idx.meta.input_dim;d++)norm+=q[d]*q[d];if(norm<=0)return -2;
    for(int d=0;d<1024;d++)r->q.qn[d]=d<r->idx.meta.input_dim?q[d]/sqrtf(norm):0;
    rot_seeded(r->q.qn,r->q.qr,r->idx.sgn,1024);ResidualFissionScore score={{&r->q,UINT32_MAX,0,0,0},NULL};
    uint32_t*ids=malloc(rr*4);float*scores=malloc(rr*4);if(!ids||!scores)return -3;
    AnchorLiveIO io=r->io;int n=anchor_live_search_fission(r->l,probes,r->q.qn,NULL,ids,scores,0,rr,&st->scored,&st->bytes,residual_score_fission,&score,&io);
    if(n>=10){memcpy(out,ids,40);memcpy(values,scores,40);}free(ids);free(scores);
    st->pages=io.code_reads;st->rerank_reads=io.rerank_reads;st->rerank_bytes=io.rerank_reads*4096;st->route_ms=io.route_ms;st->read_ms=io.io_ms;st->score_ms=io.score_ms;st->rerank_ms=io.rerank_ms;st->total_ms=now_ms()-t;st->rounds=io.submits;
    return n<10?n:10;
}
void pg_reference_close(void*ptr){PgReference*r=ptr;if(!r)return;io_uring_queue_exit(&r->ring);pg_ro_live_free(r->l);free(r->io.buffer[0]);free(r->io.buffer[1]);free(r->idx.sgn);free(r->q.qn);free(r->q.qr);free(r->q.vf);free(r->q.c8);free(r);}

#include "directory.inc"
