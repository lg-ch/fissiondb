/* Immutable research fixture: same cell routing, 128/256/384/512 -> 512 residual cascade.
 * Includes production scorers/reference adapter, never opens a mutable index.
 * The prefix estimate is deliberately not advertised as a recall guarantee.
 */
#include "page_graph.c"

#ifndef RC_BITS
#define RC_BITS 128u
#endif
#ifndef RC_TOTAL_BITS
#define RC_TOTAL_BITS 512u
#endif
#if RC_TOTAL_BITS != 32 && RC_TOTAL_BITS != 64 && RC_TOTAL_BITS != 128 && RC_TOTAL_BITS != 256 && RC_TOTAL_BITS != 512
#error "RC_TOTAL_BITS must be 32, 64, 128, 256 or 512"
#endif
#if (RC_BITS != 32 && RC_BITS != 64 && RC_BITS != 128 && RC_BITS != 256 && RC_BITS != 384 && RC_BITS != 512) || RC_BITS > RC_TOTAL_BITS
#error "Invalid cascade prefix width"
#endif
#define RC_PREFIX_CODE (RC_BITS/8u)
#define RC_TOTAL_CODE (RC_TOTAL_BITS/8u)
#define RC_SUFFIX_CODE (RC_TOTAL_CODE-RC_PREFIX_CODE)
#define RC_MAGIC UINT64_C(0x31435341434e4f49)
#define RC_BUFFER (8u*1024u*1024u)
#define RC_WIDTH 64u
typedef struct {
    uint64_t magic,version,K,input,D,N,seed,prefix_bytes,suffix_bytes;
    uint64_t log_bytes,log_device,log_inode;
} RcMeta;
typedef struct {uint64_t prefix,suffix,checksum;uint32_t count,reserved;} RcCell;
typedef struct {uint16_t beta,gain;uint8_t code[RC_PREFIX_CODE];} RcPrefix;
typedef struct {
    uint64_t offset;uint32_t id;
#if RC_SUFFIX_CODE > 0
    uint8_t code[RC_SUFFIX_CODE];uint32_t reserved;
#else
    /* Full-prefix ablation has no secondary sign bits. This C11 union keeps
     * the same four reserved bytes and a valid pointer for zero-byte memcpy,
     * without a nonstandard zero-length array or a larger disk record. */
    union {uint32_t reserved;uint8_t code[4];};
#endif
} RcSecondary;
typedef struct {
    double total_ms,route_ms,read_ms,score_ms,rerank_ms;
    uint64_t stage1_reads,stage1_bytes,stage1_scored,stage2_reads,stage2_bytes;
    uint64_t stage2_scored,rerank_reads,rerank_bytes,owned_bytes;
} RcStats;
typedef struct {float qa,scale;int sum,prefix_sum;int8_t weights[512];} RcWeights;
typedef struct {
    RcPrefix p;uint32_t position,route;float score;
} RcCandidate;
typedef struct {uint64_t page;uint32_t candidate,part;} RcNeed;
typedef struct {
    uint32_t count,pending,route[RC_WIDTH];uint64_t offset[RC_WIDTH];
    uint32_t length[RC_WIDTH];uint8_t*data[RC_WIDTH];
} RcBatch;
typedef struct {
    RcMeta m;RcCell*cells;int8_t*anchors,*signs;float*scales;uint64_t*checksums;
    int prefix,suffix,log,ring_ok;uint8_t*io[2];struct io_uring ring;uint64_t owned;float prefix_scale;uint32_t suffix_io_mode,max_run_pages,gap_pages,early_reject;
} RcIndex;
_Static_assert(sizeof(RcPrefix)==4+RC_PREFIX_CODE && sizeof(RcSecondary)==16+RC_SUFFIX_CODE &&
               sizeof(RcPrefix)+sizeof(RcSecondary)==20+RC_TOTAL_CODE && sizeof(RcCell)==32,"cascade disk layout");
uint32_t rc_bits(void){return RC_BITS;}
static uint64_t rc_align(uint64_t n){return (n+4095)&~UINT64_C(4095);}

/* Build a new representation; all source descriptors are O_RDONLY. */
int rc_build(const char*state_path,const char*codes_path,const char*out,uint32_t input,uint64_t seed){
    if(RC_TOTAL_BITS!=512)return -1;
    int sf=-1,cf=-1,pf=-1,tf=-1,mf=-1,rc=-1;uint8_t*state=NULL;
    RcCell*cells=NULL;uint64_t*checksums=NULL;uint8_t*records=NULL,*suffix=NULL;RcPrefix*prefix=NULL;
    struct stat ss,cs;sf=open(state_path,O_RDONLY);cf=open(codes_path,O_RDONLY);
    if(sf<0||cf<0||fstat(sf,&ss)||fstat(cf,&cs)||ss.st_size<136)goto done;
    state=malloc(ss.st_size);if(!state||pg_read(sf,state,ss.st_size,0))goto done;
    const uint64_t*h=(const uint64_t*)state;uint64_t K=h[11],J=h[12];
    if(h[0]!=UINT64_C(0x314e4f4953534946)||h[1]!=2||h[8]!=1024||!input||input>1024||
       !K||K>UINT32_MAX||J>UINT32_MAX||
       (uint64_t)ss.st_size!=128+K*(12+1024+4)+J*8+8||
       XXH64(state,ss.st_size-8,0)!=pg_u64(state+ss.st_size-8)||
       h[6]!=(uint64_t)cs.st_dev||h[7]!=(uint64_t)cs.st_ino)goto done;
    const PgCell*source=(const PgCell*)(state+128);const int8_t*anchors=(const int8_t*)(source+K);
    const float*scales=(const float*)(anchors+K*1024);
    RcMeta meta={RC_MAGIC,RC_BITS,K,input,1024,h[15],seed,0,0,h[5],h[3],h[4]};
    cells=calloc(K,sizeof(*cells));if(!cells)goto done;
    uint32_t max_count=0;
    for(uint32_t k=0;k<K;k++){
        uint32_t n=source[k].count;
        if(n>RC_BUFFER/sizeof(RcPrefix))goto done;
        if(n&&(source[k].head>=J||source[k].tail<source[k].head||source[k].tail>=J||
               (uint64_t)n>(uint64_t)(source[k].tail-source[k].head+1)*512||
               (uint64_t)source[k].head*512*84+(uint64_t)n*84>(uint64_t)cs.st_size))goto done;
        cells[k]=(RcCell){meta.prefix_bytes,meta.suffix_bytes,0,n,0};
        meta.prefix_bytes+=rc_align((uint64_t)n*sizeof(RcPrefix));meta.suffix_bytes+=rc_align((uint64_t)n*sizeof(RcSecondary));
        if(n>max_count)max_count=n;
    }
    checksums=malloc((meta.suffix_bytes/4096)*8);
    records=malloc((size_t)max_count*84);prefix=malloc(rc_align((uint64_t)max_count*sizeof(RcPrefix)));
    suffix=malloc(rc_align((uint64_t)max_count*sizeof(RcSecondary)));
    if(!checksums||!records||!prefix||!suffix)goto done;
    char path[4096];snprintf(path,sizeof(path),"%s/prefix.bin",out);pf=open(path,O_WRONLY|O_CREAT|O_EXCL,0600);
    snprintf(path,sizeof(path),"%s/suffix.bin",out);tf=open(path,O_WRONLY|O_CREAT|O_EXCL,0600);
    if(pf<0||tf<0)goto done;
    for(uint32_t k=0;k<K;k++){
        uint32_t n=cells[k].count;if(!n)continue;
        uint64_t pn=rc_align((uint64_t)n*sizeof(RcPrefix)),tn=rc_align((uint64_t)n*sizeof(RcSecondary));
        if(pg_read(cf,records,(size_t)n*84,(uint64_t)source[k].head*512*84))goto done;
        memset(prefix,0,pn);memset(suffix,0,tn);
        for(uint32_t i=0;i<n;i++){
            const uint8_t*r=records+(size_t)i*84;RcPrefix*p=prefix+i;RcSecondary*t=(RcSecondary*)suffix+i;
            if(XXH32(r,80,k)!=pg_u32(r+80))goto done;
            t->id=pg_u32(r);t->offset=pg_u64(r+4);
            if(t->id>=meta.N||t->offset>meta.log_bytes||meta.log_bytes-t->offset<80+4096)goto done;
            memcpy(&p->beta,r+12,4);memcpy(p->code,r+16,RC_PREFIX_CODE);memcpy(t->code,r+16+RC_PREFIX_CODE,RC_SUFFIX_CODE);
        }
        cells[k].checksum=XXH64(prefix,(size_t)n*sizeof(RcPrefix),k);
        for(uint64_t i=0;i<tn;i+=4096)checksums[(cells[k].suffix+i)/4096]=XXH64(suffix+i,4096,(cells[k].suffix+i)/4096);
        if(pg_write(pf,prefix,pn,cells[k].prefix)||pg_write(tf,suffix,tn,cells[k].suffix))goto done;
        if(k%2048==0){fprintf(stderr,"cascade cells %u/%llu\n",k,(unsigned long long)K);fflush(stderr);}
    }
    if(fsync(pf)||fsync(tf))goto done;
    /* Metadata checksum covers offsets, anchors, scales and every suffix page hash. */
    uint64_t length=sizeof(meta)+K*sizeof(RcCell)+K*input+K*4+meta.suffix_bytes/4096*8;
    uint8_t*data=malloc(length+8);if(!data)goto done;uint64_t at=0;
    #define RC_APPEND(p,n) do{memcpy(data+at,p,n);at+=(n);}while(0)
    RC_APPEND(&meta,sizeof(meta));RC_APPEND(cells,K*sizeof(RcCell));
    for(uint32_t k=0;k<K;k++){RC_APPEND(anchors+(size_t)k*1024,input);}
    RC_APPEND(scales,K*4);RC_APPEND(checksums,meta.suffix_bytes/4096*8);
    uint64_t hash=XXH64(data,length,0);RC_APPEND(&hash,8);
    #undef RC_APPEND
    snprintf(path,sizeof(path),"%s/meta.bin",out);mf=open(path,O_WRONLY|O_CREAT|O_EXCL,0600);
    if(mf>=0&&!pg_write(mf,data,at,0)&&!fsync(mf))rc=0;free(data);
done:
    if(sf>=0)close(sf);if(cf>=0){posix_fadvise(cf,0,0,POSIX_FADV_DONTNEED);close(cf);}
    if(pf>=0)close(pf);if(tf>=0)close(tf);if(mf>=0)close(mf);
    free(state);free(cells);free(checksums);free(records);free(prefix);free(suffix);return rc;
}

void rc_close(void*ptr){
    RcIndex*x=ptr;if(!x)return;if(x->ring_ok)io_uring_queue_exit(&x->ring);
    if(x->prefix>=0)close(x->prefix);if(x->suffix>=0)close(x->suffix);if(x->log>=0)close(x->log);
    free(x->cells);free(x->anchors);free(x->signs);free(x->scales);free(x->checksums);free(x->io[0]);free(x->io[1]);free(x);
}
void*rc_open(const char*out,const char*log_path){
    if(RC_TOTAL_BITS!=512)return NULL;
    RcIndex*x=calloc(1,sizeof(*x));if(!x)return NULL;x->prefix=x->suffix=x->log=-1;
    char path[4096];snprintf(path,sizeof(path),"%s/meta.bin",out);int fd=open(path,O_RDONLY);uint8_t*data=NULL;struct stat st;
    if(fd<0||fstat(fd,&st)||st.st_size<(off_t)(sizeof(RcMeta)+8))goto bad;
    data=malloc(st.st_size);if(!data||pg_read(fd,data,st.st_size,0))goto bad;close(fd);fd=-1;
    memcpy(&x->m,data,sizeof(x->m));RcMeta*m=&x->m;
    if(m->magic!=RC_MAGIC||!(m->version==RC_BITS||(RC_BITS==128&&m->version==1))||m->D!=1024||!m->K||m->K>UINT32_MAX||!m->input||m->input>1024||
       m->suffix_bytes%4096||m->prefix_bytes%4096||m->suffix_bytes/4096>SIZE_MAX/8||
       (uint64_t)st.st_size!=sizeof(*m)+m->K*(sizeof(RcCell)+m->input+4)+m->suffix_bytes/4096*8+8||
       XXH64(data,st.st_size-8,0)!=pg_u64(data+st.st_size-8))goto bad;
    x->cells=malloc(m->K*sizeof(RcCell));x->anchors=malloc(m->K*m->input);x->scales=malloc(m->K*4);
    x->checksums=malloc(m->suffix_bytes/4096*8);x->signs=malloc(1024);
    if(!x->cells||!x->anchors||!x->scales||!x->checksums||!x->signs||
       posix_memalign((void**)&x->io[0],4096,RC_BUFFER)||posix_memalign((void**)&x->io[1],4096,RC_BUFFER))goto bad;
    uint64_t at=sizeof(*m);memcpy(x->cells,data+at,m->K*sizeof(RcCell));at+=m->K*sizeof(RcCell);
    memcpy(x->anchors,data+at,m->K*m->input);at+=m->K*m->input;memcpy(x->scales,data+at,m->K*4);at+=m->K*4;
    memcpy(x->checksums,data+at,m->suffix_bytes/4096*8);free(data);data=NULL;
    for(uint32_t k=0;k<m->K;k++){
        RcCell*c=x->cells+k;
        if(c->prefix%4096||c->suffix%4096||c->count>RC_BUFFER/sizeof(RcPrefix)||
           c->prefix>m->prefix_bytes||rc_align((uint64_t)c->count*sizeof(RcPrefix))>m->prefix_bytes-c->prefix||
           c->suffix>m->suffix_bytes||rc_align((uint64_t)c->count*sizeof(RcSecondary))>m->suffix_bytes-c->suffix||
           !isfinite(x->scales[k])||x->scales[k]<=0)goto bad;
    }
    make_signs(x->signs,1024,m->seed ^ 0x51CA);
    snprintf(path,sizeof(path),"%s/prefix.bin",out);x->prefix=open(path,O_RDONLY|O_DIRECT);
    snprintf(path,sizeof(path),"%s/suffix.bin",out);x->suffix=open(path,O_RDONLY|O_DIRECT);x->log=open(log_path,O_RDONLY|O_DIRECT);
    if(x->prefix<0||x->suffix<0||x->log<0||fstat(x->prefix,&st)||(uint64_t)st.st_size!=m->prefix_bytes||
       fstat(x->suffix,&st)||(uint64_t)st.st_size!=m->suffix_bytes||fstat(x->log,&st)||
       (uint64_t)st.st_size!=m->log_bytes||(uint64_t)st.st_dev!=m->log_device||(uint64_t)st.st_ino!=m->log_inode||
       io_uring_queue_init(RC_WIDTH,&x->ring,0))goto bad;
    x->ring_ok=1;x->prefix_scale=512.0f/RC_BITS;x->max_run_pages=32;
    x->owned=sizeof(*x)+m->K*(sizeof(RcCell)+m->input+4)+m->suffix_bytes/4096*8+1024+2*RC_BUFFER;
    return x;
bad:if(fd>=0)close(fd);free(data);rc_close(x);return NULL;
}
/* Experimental shrinkage of the noisy prefix estimate, never of the full score.
 * A handle is single-query/thread; set this only between queries. */
int rc_set_prefix_scale(void*ptr,float factor){
    RcIndex*x=ptr;if(!x||!isfinite(factor)||factor<0)return -1;x->prefix_scale=factor;return 0;
}

int rc_configure_io(void*ptr,uint32_t mode,uint32_t max_run_pages,uint32_t gap_pages,uint32_t early_reject){
    RcIndex*x=ptr;if(!x||mode>2||!max_run_pages||max_run_pages>RC_BUFFER/4096||gap_pages>=max_run_pages||early_reject>1)return -1;
    x->suffix_io_mode=mode;x->max_run_pages=max_run_pages;x->gap_pages=gap_pages;x->early_reject=early_reject;return 0;
}

static int rc_abort(RcIndex*x){if(x->ring_ok){io_uring_queue_exit(&x->ring);x->ring_ok=0;}return -1;}
static int rc_submit(RcIndex*x,RcBatch*b,int fd){
    if(!x->ring_ok||b->pending||io_uring_sq_space_left(&x->ring)<b->count)return rc_abort(x);
    for(uint32_t i=0;i<b->count;i++){
        struct io_uring_sqe*s=io_uring_get_sqe(&x->ring);if(!s)return rc_abort(x);
        io_uring_prep_read(s,fd,b->data[i],b->length[i],b->offset[i]);s->user_data=i;
    }
    b->pending=b->count;uint32_t submitted=0;
    while(submitted<b->count){int n=io_uring_submit(&x->ring);if(n==-EINTR)continue;if(n<=0)return rc_abort(x);submitted+=n;}
    return 0;
}
static int rc_wait(RcIndex*x,RcBatch*b,int allow_log_tail){
    int bad=0;while(b->pending){struct io_uring_cqe*c;int e=io_uring_wait_cqe(&x->ring,&c);if(e==-EINTR)continue;if(e<0)return rc_abort(x);
        uint32_t at=c->user_data;if(at>=b->count)bad=1;
        else {uint64_t expected=b->length[at];if(allow_log_tail&&expected>x->m.log_bytes-b->offset[at])expected=x->m.log_bytes-b->offset[at];if(c->res<0||(uint64_t)c->res!=expected)bad=1;}
        io_uring_cqe_seen(&x->ring,c);b->pending--;}
    return bad?-1:0;
}
static void rc_weights(RcIndex*x,uint32_t cell,const float*qn,const float*qr,RcWeights*w){
    float a[1024]={0},ar[1024],weights[512],mx=0;double norm=0;
    const int8_t*center=x->anchors+(size_t)cell*x->m.input;
    for(uint32_t d=0;d<x->m.input;d++)norm+=(int)center[d]*(int)center[d];
    float scale=1/sqrt(norm);for(uint32_t d=0;d<x->m.input;d++)a[d]=center[d]*scale;
    rot_seeded(a,ar,x->signs,1024);w->qa=dotf(qn,a,1024);
    for(int d=0;d<512;d++){weights[d]=qr[d]-w->qa*ar[d];mx=fmaxf(mx,fabsf(weights[d]));}
    w->scale=mx/127;w->sum=w->prefix_sum=0;
    for(int d=0;d<512;d++){int8_t v=lrintf(weights[d]/(mx+1e-9f)*127);w->sum+=v;if(d<RC_BITS)w->prefix_sum+=v;w->weights[(d%8)*64+d/8]=v;}
}
static void rc_offer(RcCandidate*h,uint32_t*n,uint32_t cap,RcCandidate v){
    uint32_t i;if(*n<cap){i=(*n)++;while(i&&h[(i-1)/2].score>v.score){h[i]=h[(i-1)/2];i=(i-1)/2;}h[i]=v;return;}
    if(v.score<=h[0].score)return;i=0;while(2*i+1<cap){uint32_t j=2*i+1;if(j+1<cap&&h[j+1].score<h[j].score)j++;if(h[j].score>=v.score)break;h[i]=h[j];i=j;}h[i]=v;
}
static int rc_visit_cmp(const void*a,const void*b){const RcCandidate*x=a,*y=b;return x->route==y->route?(x->position>y->position)-(x->position<y->position):(x->route>y->route)-(x->route<y->route);}
static int rc_need_cmp(const void*a,const void*b){const RcNeed*x=a,*y=b;return (x->page>y->page)-(x->page<y->page);}
static int rc_route_cmp(const void*a,const void*b){float x=((const PgCandidate*)a)->score,y=((const PgCandidate*)b)->score;return (y>x)-(y<x);}
static void rc_prepare(RcIndex*x,const PgCandidate*routes,uint32_t n,uint32_t*next,RcBatch*b,int buffer){
    b->count=b->pending=0;uint32_t used=0;
    while(*next<n&&b->count<RC_WIDTH){uint32_t r=*next;RcCell*c=x->cells+routes[r].id;uint32_t len=rc_align((uint64_t)c->count*sizeof(RcPrefix));
        if(len>RC_BUFFER-used)break;uint32_t i=b->count++;b->route[i]=r;b->offset[i]=c->prefix;b->length[i]=len;b->data[i]=x->io[buffer]+used;used+=len;(*next)++;}
}

#include "io_optimized.inc"

int rc_query(void*ptr,const float*q,uint32_t probes,uint32_t pool,uint32_t rr,uint32_t*out,float*values,RcStats*st){
    RcIndex*x=ptr;if(!x||!x->ring_ok||!q||!out||!values||!st||!probes||!pool||rr<10||pool<2*rr||pool>10000000||rr>1000000)return -1;
    memset(st,0,sizeof(*st));double begin=now_ms();if(probes>x->m.K)probes=x->m.K;
    PgCandidate*routes=malloc((size_t)probes*sizeof(*routes));RcWeights*weights=malloc((size_t)probes*sizeof(*weights));
    RcCandidate*hits=malloc((size_t)pool*sizeof(*hits));RcSecondary*tails=malloc((size_t)pool*sizeof(*tails));RcNeed*needs=malloc((size_t)pool*2*sizeof(*needs));
    PgCandidate*full=malloc((size_t)rr*2*sizeof(*full));uint32_t*selected=malloc((size_t)rr*4);
    RcBatch batch[2]={{0}};int result=-2;uint32_t rn=0,hn=0,nn=0,fn=0;float qn[1024]={0},qr[1024],norm=0,mx=0;int8_t q8[1024];
    if(!routes||!weights||!hits||!tails||!needs||!full||!selected)goto done;
    for(uint32_t d=0;d<x->m.input;d++)norm+=q[d]*q[d];if(!isfinite(norm)||norm<=0)goto done;
    for(uint32_t d=0;d<1024;d++){qn[d]=d<x->m.input?q[d]/sqrtf(norm):0;mx=fmaxf(mx,fabsf(qn[d]));}
    for(uint32_t d=0;d<1024;d++)q8[d]=lrintf(qn[d]*127/fmaxf(mx,1e-30f));rot_seeded(qn,qr,x->signs,1024);
    for(uint32_t k=0;k<x->m.K;k++)if(x->cells[k].count)
        pg_offer(routes,&rn,probes,(PgCandidate){k,0,doti8(q8,x->anchors+(size_t)k*x->m.input,x->m.input)*x->scales[k]});
    qsort(routes,rn,sizeof(*routes),rc_route_cmp);st->route_ms=now_ms()-begin;
    double t=now_ms();for(uint32_t r=0;r<rn;r++)rc_weights(x,routes[r].id,qn,qr,weights+r);st->score_ms+=now_ms()-t;
    uint32_t next=0;int current=0;rc_prepare(x,routes,rn,&next,batch,0);
    t=now_ms();if(rc_submit(x,batch,x->prefix)||rc_wait(x,batch,0))goto done;st->read_ms+=now_ms()-t;
    while(batch[current].count){
        int other=1-current;rc_prepare(x,routes,rn,&next,batch+other,other);t=now_ms();
        if(batch[other].count&&rc_submit(x,batch+other,x->prefix))goto done;st->read_ms+=now_ms()-t;t=now_ms();
        RcBatch*b=batch+current;
        for(uint32_t i=0;i<b->count;i++){
            uint32_t r=b->route[i],k=routes[r].id;RcCell*c=x->cells+k;RcWeights*w=weights+r;const RcPrefix*p=(const RcPrefix*)b->data[i];
            if(XXH64(p,(size_t)c->count*sizeof(RcPrefix),k)!=c->checksum){result=-3;goto done;}
            for(uint32_t j=0;j<c->count;j++){
                /* Same 512-coordinate quantizer; prefix estimates the full dot.
                 * Scaling by 512/RC_BITS assumes exchangeable rotated coordinates only. */
                int dot=2*score_tq1(p[j].code,w->weights,64,RC_BITS)-w->prefix_sum;
                float score=x->prefix_scale*dot*w->scale*h2f(p[j].gain)+h2f(p[j].beta)*w->qa;
                if(!isfinite(score)){result=-4;goto done;}
                if(x->early_reject&&hn==pool&&score<=hits[0].score)continue;
                RcCandidate v={.p=p[j],.position=j,.route=r,.score=score};rc_offer(hits,&hn,pool,v);
            }
            st->stage1_reads++;st->stage1_bytes+=b->length[i];st->stage1_scored+=c->count;
        }
        st->score_ms+=now_ms()-t;t=now_ms();if(batch[other].count&&rc_wait(x,batch+other,0))goto done;st->read_ms+=now_ms()-t;current=other;
    }
    /* Each shortlisted assignment requests one or two suffix pages; pages are sorted
     * and deduplicated across candidates before any physical read is issued. */
    t=now_ms();qsort(hits,hn,sizeof(*hits),rc_visit_cmp);for(uint32_t i=0;i<hn;i++){
        uint64_t at=x->cells[routes[hits[i].route].id].suffix+(uint64_t)hits[i].position*sizeof(RcSecondary);
        needs[nn++]=(RcNeed){at/4096,i,0};
        if(at%4096+sizeof(RcSecondary)>4096)needs[nn++]=(RcNeed){at/4096+1,i,1};
    }
    qsort(needs,nn,sizeof(*needs),rc_need_cmp);st->score_ms+=now_ms()-t;
    if(x->suffix_io_mode){
        result=rc_fetch_suffix_optimized(x,routes,hits,tails,needs,nn,st,x->max_run_pages,x->gap_pages,x->suffix_io_mode==2);
        if(result)goto done;
    } else {
    for(uint32_t first=0;first<nn;){
        RcBatch*b=batch;memset(b,0,sizeof(*b));uint32_t starts[RC_WIDTH],ends[RC_WIDTH];
        while(first<nn&&b->count<RC_WIDTH){uint32_t i=b->count++;starts[i]=first;uint64_t page=needs[first].page;
            do{first++;}while(first<nn&&needs[first].page==page);ends[i]=first;b->offset[i]=page*4096;b->length[i]=4096;b->data[i]=x->io[0]+i*4096;}
        t=now_ms();if(rc_submit(x,b,x->suffix)||rc_wait(x,b,0))goto done;st->read_ms+=now_ms()-t;t=now_ms();
        for(uint32_t i=0;i<b->count;i++){
            uint64_t page=b->offset[i]/4096;if(XXH64(b->data[i],4096,page)!=x->checksums[page]){result=-5;goto done;}
            for(uint32_t j=starts[i];j<ends[i];j++){
                RcNeed*n=needs+j;RcCandidate*c=hits+n->candidate;uint64_t at=x->cells[routes[c->route].id].suffix+(uint64_t)c->position*sizeof(RcSecondary);
                uint32_t offset=at%4096,len=sizeof(*tails);if(offset+len>4096)len=4096-offset;
                if(n->part)memcpy((uint8_t*)(tails+n->candidate)+len,b->data[i],sizeof(*tails)-len);
                else memcpy(tails+n->candidate,b->data[i]+offset,len);
            }
        }
        st->stage2_reads+=b->count;st->stage2_bytes+=(uint64_t)b->count*4096;st->score_ms+=now_ms()-t;
    }
    }
    /* Restore original assignment visitation order for score ties, matching the
     * production cell/record scan before its 2*rerank heap is formed. */
    t=now_ms();
    for(uint32_t i=0;i<hn;i++){
        RcCandidate*c=hits+i;RcWeights*w=weights+c->route;uint8_t code[64];memcpy(code,c->p.code,RC_PREFIX_CODE);memcpy(code+RC_PREFIX_CODE,tails[i].code,RC_SUFFIX_CODE);
        int dot=2*score_tq1(code,w->weights,64,512)-w->sum;
        float score=dot*w->scale*h2f(c->p.gain)+h2f(c->p.beta)*w->qa;
        pg_offer(full,&fn,rr*2,(PgCandidate){tails[i].id,tails[i].offset,score});
    }
    st->stage2_scored=hn;qsort(full,fn,sizeof(*full),rc_route_cmp);uint32_t used=0;
    for(uint32_t i=0;i<fn&&used<rr;i++){int dup=0;for(uint32_t j=0;j<used;j++)if(full[selected[j]].id==full[i].id){dup=1;break;}if(!dup)selected[used++]=i;}
    st->score_ms+=now_ms()-t;t=now_ms();Hit final[10];uint32_t finaln=0;
    for(uint32_t first=0;first<used;first+=RC_WIDTH){RcBatch*b=batch;memset(b,0,sizeof(*b));b->count=used-first;if(b->count>RC_WIDTH)b->count=RC_WIDTH;
        for(uint32_t j=0;j<b->count;j++){uint64_t at=full[selected[first+j]].offset+80;b->offset[j]=at&~UINT64_C(4095);b->length[j]=rc_align(at-b->offset[j]+4096);b->data[j]=x->io[0]+j*8192;}
        if(rc_submit(x,b,x->log)||rc_wait(x,b,1))goto done;
        for(uint32_t j=0;j<b->count;j++){PgCandidate*c=full+selected[first+j];uint64_t at=c->offset+80;const float*v=(const float*)(b->data[j]+at-b->offset[j]);
            /* Match production fission's exact scalar accumulation expression. */
            float score=0;for(uint32_t d=0;d<1024;d++)score+=qn[d]*v[d];Hit h={score,c->id};
            if(finaln<10)heap_push(final,&finaln,h,0);else if(better(h,final[0])){heap_pop(final,&finaln,0);heap_push(final,&finaln,h,0);}st->rerank_bytes+=b->length[j];}
        st->rerank_reads+=b->count;
    }
    qsort(final,finaln,sizeof(Hit),compare);for(uint32_t i=0;i<finaln;i++){out[i]=final[i].id;values[i]=final[i].score;}result=finaln;st->rerank_ms=now_ms()-t;
done:
    if(batch[0].pending||batch[1].pending)rc_abort(x);
    st->total_ms=now_ms()-begin;st->owned_bytes=x->owned+(uint64_t)probes*(sizeof(*routes)+sizeof(*weights))+
        (uint64_t)pool*(sizeof(*hits)+sizeof(*tails)+2*sizeof(*needs))+(uint64_t)rr*(2*sizeof(*full)+4);
    free(routes);free(weights);free(hits);free(tails);free(needs);free(full);free(selected);return result;
}

#include "repack.inc"

#include "bonus_query.inc"
