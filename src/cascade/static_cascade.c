/* Immutable cascade adapter for frozen 1..1024d residual snapshots.
 * The original index, residuals and f16 base are opened read-only. Conversion
 * preserves every original assignment and its beta/gain/sign bits. The public
 * frozen engine supplies the reference; no production implementation is edited.
 * This is deliberately distinct from the live float32-log cascade format.
 */
#include "residual_cascade.c"
#include <stdatomic.h>
#define SC_MAGIC UINT64_C(0x3143535441545352)

uint32_t sc_bits(void){return RC_BITS;}
uint32_t sc_total_bits(void){return RC_TOTAL_BITS;}
/* V1 (plain prefix width) remains byte-compatible for the historical 1024d
 * files. V2 binds prefix width and encoded payload width explicitly. */
#define SC_VERSION2 (UINT64_C(2)<<32)
static uint64_t sc_version(uint32_t input,uint32_t dim){
    return input==1024&&dim==1024&&RC_TOTAL_BITS==512 ? RC_BITS :
        SC_VERSION2|((uint64_t)RC_TOTAL_BITS<<16)|RC_BITS;
}
uint32_t sc_input_dim(void*ptr){RcIndex*x=ptr;return x&&x->m.magic==SC_MAGIC?(uint32_t)x->m.input:0;}
uint32_t sc_transform_dim(void*ptr){RcIndex*x=ptr;return x&&x->m.magic==SC_MAGIC?(uint32_t)x->m.D:0;}
/* The first member preserves the existing RcIndex ABI. Only immutable static
 * handles use this wrapper; the live research adapter is deliberately separate.
 * Each context owns its ring, fds, configuration and two aligned IO buffers.
 * The original context keeps the shared arrays alive until the last close. */
typedef struct {
    RcIndex index;
    RcIndex*owner;
    _Atomic uint32_t references;
    _Atomic uint32_t retired;
} ScContext;
static RcIndex*sc_owner(RcIndex*x){return x?((ScContext*)x)->owner:NULL;}
static void sc_release_io(RcIndex*x){
    if(x->ring_ok){io_uring_queue_exit(&x->ring);x->ring_ok=0;}
    if(x->prefix>=0)close(x->prefix);if(x->suffix>=0)close(x->suffix);if(x->log>=0)close(x->log);
    x->prefix=x->suffix=x->log=-1;
    free(x->io[0]);free(x->io[1]);x->io[0]=x->io[1]=NULL;
}
void sc_close(void*ptr){
    RcIndex*x=ptr;if(!x)return;RcIndex*owner=sc_owner(x);
    sc_release_io(x);
    if(x==owner)atomic_store_explicit(&((ScContext*)owner)->retired,1,memory_order_release);
    if(x!=owner)free(x);
    if(atomic_fetch_sub_explicit(&((ScContext*)owner)->references,1,memory_order_acq_rel)==1)rc_close(owner);
}
/* The source handle must be open and idle while forking, just as for IO
 * reconfiguration. Other sessions may search/fork/close concurrently. */
void*sc_fork(void*ptr){
    RcIndex*source=ptr;if(!source||source->m.magic!=SC_MAGIC||!source->ring_ok)return NULL;
    ScContext*context=calloc(1,sizeof(*context));if(!context)return NULL;
    RcIndex*x=&context->index;*x=*source;
    x->prefix=x->suffix=x->log=-1;x->ring_ok=0;x->io[0]=x->io[1]=NULL;
    memset(&x->ring,0,sizeof(x->ring));
    if(posix_memalign((void**)&x->io[0],4096,RC_BUFFER)||posix_memalign((void**)&x->io[1],4096,RC_BUFFER))goto bad;
    x->prefix=fcntl(source->prefix,F_DUPFD_CLOEXEC,0);
    x->suffix=fcntl(source->suffix,F_DUPFD_CLOEXEC,0);
    x->log=fcntl(source->log,F_DUPFD_CLOEXEC,0);
    if(x->prefix<0||x->suffix<0||x->log<0||io_uring_queue_init(RC_WIDTH,&x->ring,0))goto bad;
    x->ring_ok=1;context->owner=sc_owner(source);
    atomic_fetch_add_explicit(&((ScContext*)context->owner)->references,1,memory_order_relaxed);
    return x;
bad:sc_release_io(x);free(context);return NULL;
}
/* Allocation accounting excludes per-query scratch and kernel ring memory.
 * Shared bytes are charged once per owner; private bytes once per live handle. */
int sc_session_memory(void*ptr,uint64_t out[3]){
    RcIndex*x=ptr;if(!x||!out||x->m.magic!=SC_MAGIC||!x->ring_ok)return -1;
    RcIndex*owner=sc_owner(x);out[1]=sizeof(ScContext)+2*RC_BUFFER;
    out[0]=owner->owned-out[1];
    /* A closed original retains only this small ownership header while its
     * children are alive; its buffers/ring/fds have already been released. */
    if(atomic_load_explicit(&((ScContext*)owner)->retired,memory_order_acquire))out[0]+=sizeof(ScContext);
    out[2]=atomic_load_explicit(&((ScContext*)owner)->references,memory_order_relaxed);return 0;
}

static int sc_same_stat(const struct stat*a,const struct stat*b){
    return a->st_dev==b->st_dev&&a->st_ino==b->st_ino&&a->st_size==b->st_size&&
           a->st_mtim.tv_sec==b->st_mtim.tv_sec&&a->st_mtim.tv_nsec==b->st_mtim.tv_nsec;
}
#include "static_categories.inc"
#include "static_ranges.inc"
#include "static_prefix_pages.inc"

/* Both predicate families share the original bounded slot masks and IO ring.
 * Numeric ranges refine the category mask before the prefix candidate heap. */
static int scf_plan_begin(ScCatPlan*p){
    if(scc_plan_begin(p))return -1;
    if(p->range_plan&&sr_plan_begin(p))return -1;
    /* Strictly ordered, validated exclusions contain each slot at most once.
     * A fully shadowed cell must not consume the routing probe budget. */
    if(p->nexcluded){
        double begin=now_ms();
        for(uint32_t first=0;first<p->nexcluded;){
            uint32_t cell=(uint32_t)(p->excluded[first]>>32),end=first+1;
            while(end<p->nexcluded&&(p->excluded[end]>>32)==cell)end++;
            if(end-first==p->x->cells[cell].count&&p->eligible[cell]){
                p->eligible[cell]=0;p->stats->eligible_cells--;
            }
            first=end;
        }
        p->stats->metadata_ns+=(uint64_t)((now_ms()-begin)*1e6);
    }
    return 0;
}
static int scf_batch_masks(ScCatPlan*p,const PgCandidate*routes,const RcBatch*b,uint32_t*offsets){
    uint64_t before=p->stats->matched_assignments;
    if(scc_batch_masks(p,routes,b,offsets))return -1;
    if(!p->range_plan&&!p->nexcluded)return 0;
    p->stats->matched_assignments=before;
    if(p->range_plan&&sr_batch_masks(p,routes,b,offsets))return -1;
    double start=now_ms();uint64_t matched=0;
    for(uint32_t i=0;i<b->count;i++){
        uint32_t cell=routes[b->route[i]].id,count=p->x->cells[cell].count;
        uint64_t first=(uint64_t)cell<<32;uint32_t lo=0,hi=p->nexcluded;
        while(lo<hi){uint32_t mid=lo+(hi-lo)/2;if(p->excluded[mid]<first)lo=mid+1;else hi=mid;}
        for(uint32_t at=lo;at<p->nexcluded&&(p->excluded[at]>>32)==cell;at++)
            p->mask[offsets[i]+(uint32_t)p->excluded[at]]=0;
        for(uint32_t j=0;j<count;j++)matched+=p->mask[offsets[i]+j];
    }
    p->stats->matched_assignments+=matched;
    p->stats->metadata_ns+=(uint64_t)((now_ms()-start)*1e6);
    return 0;
}

/* Bounded helpers for an exact, disk-backed live overlay. Half conversion is
 * round-to-nearest-even, independent of the process floating-point mode. */
static uint16_t sc_f16(float value){
    uint32_t bits;memcpy(&bits,&value,4);uint16_t sign=(bits>>16)&0x8000;
    int e=(int)((bits>>23)&255)-112;uint32_t m=bits&0x7fffff;
    if(e<=0){if(e<-10)return sign;m|=0x800000;unsigned shift=(unsigned)(14-e);
        return sign|(uint16_t)((m+((UINT32_C(1)<<(shift-1))-1)+((m>>shift)&1))>>shift);}
    m+=0xfff+((m>>13)&1);if(m&0x800000){m=0;e++;}
    return sign|(uint16_t)((unsigned)e<<10)|(uint16_t)(m>>13);
}
int sc_normalize_vector_f16_dim(const float*v,uint16_t*out,uint32_t dim){
    if(!v||!out||!dim||dim>1024)return -1;float norm=0;
    for(uint32_t d=0;d<dim;d++){if(!isfinite(v[d]))return -1;norm+=v[d]*v[d];}
    if(!isfinite(norm)||norm<=0)return -1;
    for(uint32_t d=0;d<dim;d++)out[d]=sc_f16(v[d]/sqrtf(norm));return 0;
}
int sc_score_f16_batch_dim(const float*q,const uint16_t*rows,uint32_t n,float*out,uint32_t dim){
    if(!q||!dim||dim>1024||n>1024||(n&&(!rows||!out)))return -1;
    float norm=0,qn[1024]={0},vf[1024];uint32_t D=8;while(D<dim)D*=2;
    for(uint32_t d=0;d<dim;d++){if(!isfinite(q[d]))return -1;norm+=q[d]*q[d];}
    if(!isfinite(norm)||norm<=0)return -1;
    for(uint32_t d=0;d<dim;d++)qn[d]=q[d]/sqrtf(norm);
    for(uint64_t i=0;i<(uint64_t)n*dim;i++)if((rows[i]&0x7c00)==0x7c00)return -1;
    for(uint32_t i=0;i<n;i++){row_f16_padded(rows+(size_t)i*dim,vf,dim,D);out[i]=dotf(qn,vf,D);}
    return 0;
}
/* Retained old ABI for existing 1024d callers. */
int sc_normalize_vector_f16(const float*v,uint16_t*out){return sc_normalize_vector_f16_dim(v,out,1024);}
int sc_score_f16_batch(const float*q,const uint16_t*rows,uint32_t n,float*out){return sc_score_f16_batch_dim(q,rows,n,out,1024);}

static AnchorIndex*sc_source_open(const char*index,const char*residual,const char*base){
    AnchorIndex*idx=anchor_index_open(index,base,1);struct stat st;uint32_t h[2];
    if(!idx)return NULL;
    if(idx->meta.dim>1024||idx->meta.input_dim<1||idx->meta.input_dim>1024||
       idx->meta.n<0||(uint64_t)idx->meta.n>=UINT32_MAX||idx->live||
       anchor_index_enable_residual(idx,residual)||
       idx->residual_bits*idx->residual_cdim!=RC_TOTAL_BITS||
       fstat(idx->basefd,&st)||pg_read(idx->basefd,h,8,0)||h[0]!=(uint64_t)idx->meta.n||
       h[1]!=(uint32_t)idx->meta.input_dim||(uint64_t)st.st_size!=8+(uint64_t)h[0]*h[1]*2){
        anchor_index_close(idx);return NULL;}
    /* Routing omits padded coordinates in RAM. Reject nonzero padding rather
     * than changing a pre-existing routing geometry during conversion. */
    for(int k=0;k<idx->meta.K;k++)for(int d=idx->meta.input_dim;d<idx->meta.dim;d++)
        if(idx->A8[(size_t)k*idx->meta.dim+d]){anchor_index_close(idx);return NULL;}
    return idx;
}

int sc_build(const char*index,const char*residual,const char*base,const char*out){
    AnchorIndex*idx=sc_source_open(index,residual,base);if(!idx)return -1;
    int pf=-1,tf=-1,mf=-1,rc=-1;RcCell*cells=NULL;uint64_t*checksums=NULL;
    uint8_t*records=NULL,*suffix=NULL,*data=NULL;RcPrefix*prefix=NULL;
    struct stat original_base,original_codes,after;uint64_t K=idx->meta.K;
    if(fstat(idx->basefd,&original_base)||fstat(idx->residual_fd,&original_codes))goto done;
    uint32_t input=idx->meta.input_dim,D=idx->meta.dim,entry=residual_source_entry(idx);
    RcMeta meta={SC_MAGIC,sc_version(input,D),K,input,D,idx->meta.n,idx->meta.seed,0,0,
                 original_base.st_size,original_base.st_dev,original_base.st_ino};
    cells=calloc(K,sizeof(*cells));if(!cells)goto done;uint32_t max_count=0;
    for(uint32_t k=0;k<K;k++){
        uint64_t n=(idx->offs[k+1]-idx->offs[k])/entry;
        if(n>RC_BUFFER/sizeof(RcPrefix))goto done;
        cells[k]=(RcCell){meta.prefix_bytes,meta.suffix_bytes,0,(uint32_t)n,0};
        meta.prefix_bytes+=rc_align(n*sizeof(RcPrefix));meta.suffix_bytes+=rc_align(n*sizeof(RcSecondary));
        if(n>max_count)max_count=n;
    }
    checksums=malloc(meta.suffix_bytes?meta.suffix_bytes/4096*8:8);records=malloc(max_count?(size_t)max_count*72:1);
    prefix=malloc(max_count?rc_align((uint64_t)max_count*sizeof(RcPrefix)):4096);
    suffix=malloc(max_count?rc_align((uint64_t)max_count*sizeof(RcSecondary)):4096);
    if(!checksums||!records||!prefix||!suffix)goto done;
    char path[4096];
    if(snprintf(path,sizeof(path),"%s/prefix.bin",out)>=(int)sizeof(path))goto done;
    pf=open(path,O_WRONLY|O_CREAT|O_EXCL,0600);
    if(snprintf(path,sizeof(path),"%s/suffix.bin",out)>=(int)sizeof(path))goto done;
    tf=open(path,O_WRONLY|O_CREAT|O_EXCL,0600);if(pf<0||tf<0)goto done;
    for(uint32_t k=0;k<K;k++){
        uint32_t n=cells[k].count;if(!n)continue;
        uint64_t pn=rc_align((uint64_t)n*sizeof(RcPrefix)),tn=rc_align((uint64_t)n*sizeof(RcSecondary));
        if(pg_read(idx->residual_fd,records,(size_t)n*72,idx->offs[k]/entry*72))goto done;
        memset(prefix,0,pn);memset(suffix,0,tn);
        for(uint32_t i=0;i<n;i++){
            const uint8_t*r=records+(size_t)i*72;RcPrefix*p=prefix+i;RcSecondary*t=(RcSecondary*)suffix+i;
            t->id=pg_u32(r);if(t->id>=meta.N)goto done;
            t->offset=8+(uint64_t)t->id*input*2;
            memcpy(&p->beta,r+4,4);memcpy(p->code,r+8,RC_PREFIX_CODE);memcpy(t->code,r+8+RC_PREFIX_CODE,RC_SUFFIX_CODE);
            if(!isfinite(h2f(p->beta))||!isfinite(h2f(p->gain))||h2f(p->gain)<0)goto done;
        }
        cells[k].checksum=XXH64(prefix,(size_t)n*sizeof(RcPrefix),k);
        for(uint64_t i=0;i<tn;i+=4096)checksums[(cells[k].suffix+i)/4096]=XXH64(suffix+i,4096,(cells[k].suffix+i)/4096);
        if(pg_write(pf,prefix,pn,cells[k].prefix)||pg_write(tf,suffix,tn,cells[k].suffix))goto done;
        if(k%2048==0){fprintf(stderr,"static cascade cells %u/%llu\n",k,(unsigned long long)K);fflush(stderr);}
    }
    if(fsync(pf)||fsync(tf)||fstat(idx->basefd,&after)||!sc_same_stat(&original_base,&after)||
       fstat(idx->residual_fd,&after)||!sc_same_stat(&original_codes,&after))goto done;
    uint64_t length=sizeof(meta)+K*sizeof(RcCell)+K*input+K*4+meta.suffix_bytes/4096*8;
    data=malloc(length+8);if(!data)goto done;uint64_t at=0;
    #define SC_APPEND(p,n) do{memcpy(data+at,p,n);at+=(n);}while(0)
    SC_APPEND(&meta,sizeof(meta));SC_APPEND(cells,K*sizeof(RcCell));for(uint64_t k=0;k<K;k++){SC_APPEND(idx->A8+k*D,input);}
    /* Static production routing uses the globally quantized anchor dot without
     * per-cell scaling. Ones retain the shared metadata layout, not a rescale. */
    for(uint64_t k=0;k<K;k++){float one=1;SC_APPEND(&one,4);}
    SC_APPEND(checksums,meta.suffix_bytes/4096*8);uint64_t hash=XXH64(data,length,0);SC_APPEND(&hash,8);
    #undef SC_APPEND
    if(snprintf(path,sizeof(path),"%s/meta.bin",out)>=(int)sizeof(path))goto done;
    mf=open(path,O_WRONLY|O_CREAT|O_EXCL,0600);if(mf>=0&&!pg_write(mf,data,at,0)&&!fsync(mf))rc=0;
done:
    if(pf>=0)close(pf);if(tf>=0)close(tf);if(mf>=0)close(mf);
    free(cells);free(checksums);free(records);free(prefix);free(suffix);free(data);anchor_index_close(idx);return rc;
}

/* Match residual_anchor's float normalization (live fission uses double).
 * Match the exact expression/order of production residual_score_live. */
/* Keep the historical 1024d expression order and compile-time widths. Besides
 * parity, constants are required to specialize the rotation and interleaving;
 * runtime divisions here are repeated for every weight of every routed cell. */
#if RC_TOTAL_BITS == 512
static inline __attribute__((always_inline)) void sc_weights_1024(RcIndex*x,uint32_t cell,const float*qn,const float*qr,RcWeights*w){
    float a[1024],ar[1024],weights[512],mx=0,norm=0;
    const int8_t*center=x->anchors+(size_t)cell*1024;
    for(int d=0;d<1024;d++){a[d]=center[d];norm+=a[d]*a[d];}
    float inv=1/sqrtf(norm);for(int d=0;d<1024;d++)a[d]*=inv;
    rot_seeded(a,ar,x->signs,1024);w->qa=dotf(qn,a,1024);
    for(int d=0;d<512;d++){weights[d]=qr[d]-w->qa*ar[d];mx=fmaxf(mx,fabsf(weights[d]));}
    w->scale=mx/127;w->sum=w->prefix_sum=0;
    for(int d=0;d<512;d++){int8_t v=(int8_t)lrintf(weights[d]/(mx+1e-9f)*127);w->sum+=v;if(d<RC_BITS)w->prefix_sum+=v;w->weights[(d%8)*64+d/8]=v;}
}
#endif
static void sc_weights(RcIndex*x,uint32_t cell,const float*qn,const float*qr,RcWeights*w){
#if RC_TOTAL_BITS == 512
    if(x->m.input==1024&&x->m.D==1024){sc_weights_1024(x,cell,qn,qr,w);return;}
#endif
    float a[1024]={0},ar[1024],weights[512],mx=0,norm=0;
    uint32_t D=x->m.D,input=x->m.input,bits=residual_bits_for(D),cd=residual_dim_for(D);
    uint32_t streams=8/bits,stride=cd/streams,prefix=RC_BITS/bits;
    const int8_t*center=x->anchors+(size_t)cell*input;
    for(uint32_t d=0;d<input;d++){a[d]=center[d];norm+=a[d]*a[d];}
    float inv=1/sqrtf(norm);for(uint32_t d=0;d<D;d++)a[d]*=inv;
    rot_seeded(a,ar,x->signs,D);w->qa=dotf(qn,a,D);
    for(uint32_t d=0;d<cd;d++){weights[d]=qr[d]-w->qa*ar[d];mx=fmaxf(mx,fabsf(weights[d]));}
    w->scale=mx/127;w->sum=w->prefix_sum=0;
    for(uint32_t d=0;d<cd;d++){int8_t v=(int8_t)lrintf(weights[d]/(mx+1e-9f)*127);w->sum+=v;if(d<prefix)w->prefix_sum+=v;w->weights[(d%streams)*stride+d/streams]=v;}
}
/* Must inline into candidate loops: prefix/full widths are compile-time
 * constants there. An out-of-line dispatcher adds a call and repeated format
 * tests for millions of candidates and prevents the original SIMD schedule. */
static inline __attribute__((always_inline)) int sc_code_dot(uint32_t bits,const RcWeights*w,const uint8_t*code,uint32_t stored_bits){
    uint32_t cd=stored_bits/bits,stride=RC_TOTAL_CODE;
    int sum=stored_bits==RC_TOTAL_BITS?w->sum:w->prefix_sum;
    if(bits==1)return 2*score_tq1(code,w->weights,stride,cd)-sum;
    if(bits==2)return 2*score_tq2(code,w->weights,w->weights+stride,w->weights+2*stride,w->weights+3*stride,cd)+sum;
    return 2*score_tq4(code,w->weights,w->weights+stride,cd)+sum;
}


/* Choose the quantizer ONCE per cell. Keeping the specialized scanner out of
 * the large IO orchestration function prevents compiler code-size heuristics
 * from merging TQ1/TQ2/TQ4 back into a per-candidate format dispatch. The loop
 * body is shared, including ties, finite checks, masks and candidate admission. */
#define SC_SCAN_ARGS float prefix_scale,uint32_t early_reject,const RcWeights*w,const RcPrefix*p,uint32_t count,const uint8_t*mask,uint32_t route,RcCandidate*hits,uint32_t*hn,uint32_t pool,RcStats*st
#define SC_SCAN_VALUES prefix_scale,early_reject,w,p,count,mask,route,hits,hn,pool,st
static inline __attribute__((always_inline)) int sc_scan_prefix_impl(uint32_t bits,SC_SCAN_ARGS){
    for(uint32_t j=0;j<count;j++){
        if(mask&&!mask[j])continue;
        if(mask)st->stage1_scored++;
        int dot=sc_code_dot(bits,w,p[j].code,RC_BITS);
        float score=prefix_scale*dot*w->scale*h2f(p[j].gain)+h2f(p[j].beta)*w->qa;
        if(!isfinite(score))return -4;
        if(early_reject&&*hn==pool&&score<=hits[0].score)continue;
        RcCandidate v={.p=p[j],.position=j,.route=route,.score=score};rc_offer(hits,hn,pool,v);
    }
    return 0;
}
static __attribute__((noinline)) int sc_scan_prefix_tq1(SC_SCAN_ARGS){return sc_scan_prefix_impl(1,SC_SCAN_VALUES);}
static __attribute__((noinline)) int sc_scan_prefix_tq2(SC_SCAN_ARGS){return sc_scan_prefix_impl(2,SC_SCAN_VALUES);}
static __attribute__((noinline)) int sc_scan_prefix_tq4(SC_SCAN_ARGS){return sc_scan_prefix_impl(4,SC_SCAN_VALUES);}
static inline int sc_scan_prefix(uint32_t bits,SC_SCAN_ARGS){
    if(bits==1)return sc_scan_prefix_tq1(SC_SCAN_VALUES);
    if(bits==2)return sc_scan_prefix_tq2(SC_SCAN_VALUES);
    return sc_scan_prefix_tq4(SC_SCAN_VALUES);
}
#undef SC_SCAN_ARGS
#undef SC_SCAN_VALUES

void*sc_open(const char*out,const char*log_path){
    ScContext*context=calloc(1,sizeof(*context));if(!context)return NULL;
    RcIndex*x=&context->index;context->owner=x;atomic_init(&context->references,1);atomic_init(&context->retired,0);
    x->prefix=x->suffix=x->log=-1;
    char path[4096];snprintf(path,sizeof(path),"%s/meta.bin",out);int fd=open(path,O_RDONLY);uint8_t*data=NULL;struct stat st;
    if(fd<0||fstat(fd,&st)||st.st_size<(off_t)(sizeof(RcMeta)+8))goto bad;
    data=malloc(st.st_size);if(!data||pg_read(fd,data,st.st_size,0))goto bad;close(fd);fd=-1;
    memcpy(&x->m,data,sizeof(x->m));RcMeta*m=&x->m;
    if(m->magic!=SC_MAGIC||!m->input||m->input>1024||m->D<8||m->D>1024||(m->D&(m->D-1))||m->input>m->D||
       m->version!=sc_version(m->input,m->D)||residual_bits_for(m->D)*residual_dim_for(m->D)!=RC_TOTAL_BITS||
       m->N>=UINT32_MAX||!m->K||m->K>UINT32_MAX||
       m->suffix_bytes%4096||m->prefix_bytes%4096||m->suffix_bytes/4096>SIZE_MAX/8||
       (uint64_t)st.st_size!=sizeof(*m)+m->K*(sizeof(RcCell)+m->input+4)+m->suffix_bytes/4096*8+8||
       XXH64(data,st.st_size-8,0)!=pg_u64(data+st.st_size-8))goto bad;
    x->cells=malloc(m->K*sizeof(RcCell));x->anchors=malloc(m->K*m->input);x->scales=malloc(m->K*4);
    x->checksums=malloc(m->suffix_bytes?m->suffix_bytes/4096*8:8);x->signs=malloc(m->D);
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
           x->scales[k]!=1)goto bad;
        if(c->count){
            uint64_t norm=0;for(uint32_t d=0;d<m->input;d++){int a=x->anchors[(size_t)k*m->input+d];norm+=(uint64_t)(a*a);}
            if(!norm)goto bad;
        }
    }
    make_signs(x->signs,m->D,m->seed ^ 0x51CA);
    snprintf(path,sizeof(path),"%s/prefix.bin",out);x->prefix=open(path,O_RDONLY|O_DIRECT);
    snprintf(path,sizeof(path),"%s/suffix.bin",out);x->suffix=open(path,O_RDONLY|O_DIRECT);x->log=open(log_path,O_RDONLY|O_DIRECT);
    if(x->prefix<0||x->suffix<0||x->log<0||fstat(x->prefix,&st)||(uint64_t)st.st_size!=m->prefix_bytes||
       fstat(x->suffix,&st)||(uint64_t)st.st_size!=m->suffix_bytes||fstat(x->log,&st)||
       (uint64_t)st.st_size!=m->log_bytes||(uint64_t)st.st_dev!=m->log_device||(uint64_t)st.st_ino!=m->log_inode||
       io_uring_queue_init(RC_WIDTH,&x->ring,0))goto bad;
    x->ring_ok=1;x->prefix_scale=(float)RC_TOTAL_BITS/RC_BITS;x->max_run_pages=32;
    x->owned=sizeof(*context)+m->K*(sizeof(RcCell)+m->input+4)+(m->suffix_bytes?m->suffix_bytes/4096*8:8)+m->D+2*RC_BUFFER;
    return x;
bad:if(fd>=0)close(fd);free(data);rc_close(x);return NULL;
}

/* Enumerate one immutable cell without materializing the corpus. A count-only
 * call performs no IO; the data call authenticates every suffix page first. */
int sc_assignment_cell(void*ptr,uint32_t cell,uint32_t*ids,uint32_t capacity){
    RcIndex*x=ptr;if(!x||x->m.magic!=SC_MAGIC||cell>=x->m.K)return -1;
    RcCell*c=x->cells+cell;if(!ids&&!capacity)return (int)c->count;
    if(!ids||capacity<c->count)return -1;if(!c->count)return 0;
    uint64_t bytes=rc_align((uint64_t)c->count*sizeof(RcSecondary));uint8_t*data=NULL;
    if(bytes>SIZE_MAX||posix_memalign((void**)&data,4096,(size_t)bytes))return -2;
    int result=-3;if(pg_read(x->suffix,data,(size_t)bytes,c->suffix))goto done;
    for(uint64_t at=0;at<bytes;at+=4096){uint64_t page=(c->suffix+at)/4096;
        if(XXH64(data+at,4096,page)!=x->checksums[page])goto done;}
    const RcSecondary*r=(const RcSecondary*)data;
    for(uint32_t i=0;i<c->count;i++)if(r[i].id>=x->m.N||r[i].offset!=8+(uint64_t)r[i].id*x->m.input*2)goto done;
    for(uint32_t i=0;i<c->count;i++)ids[i]=r[i].id;result=(int)c->count;
done:free(data);return result;
}

/* Preserve native routing over empty cells, then omit only zero-byte reads. */
static void sc_prepare(RcIndex*x,const PgCandidate*routes,uint32_t n,uint32_t*next,RcBatch*b,int buffer){
    b->count=b->pending=0;uint32_t used=0;
    while(*next<n&&b->count<RC_WIDTH){
        uint32_t r=*next;RcCell*c=x->cells+routes[r].id;
        if(!c->count){(*next)++;continue;}
        uint32_t len=rc_align((uint64_t)c->count*sizeof(RcPrefix));
        if(len>RC_BUFFER-used)break;
        uint32_t i=b->count++;b->route[i]=r;b->offset[i]=c->prefix;b->length[i]=len;b->data[i]=x->io[buffer]+used;
        used+=len;(*next)++;
    }
}

#include "static_cascade_pages.inc"

static int sc_query_impl(void*ptr,const float*q,uint32_t probes,uint32_t pool,uint32_t rr,uint32_t top_k,uint32_t*out,float*values,RcStats*st,ScCatPlan*filter,ScPrefixPages*pages){
    RcIndex*x=ptr;if(!x||x->m.magic!=SC_MAGIC||!x->ring_ok||!q||!out||!values||!st||!probes||!pool||rr<10||pool<2*rr||pool>10000000||rr>1000000||!top_k||top_k>rr)return -1;
    if(pages&&(!filter||pages->owner!=sc_owner(x)))return -1;
    memset(st,0,sizeof(*st));double begin=now_ms();if(probes>x->m.K)probes=x->m.K;
    PgCandidate*routes=malloc((size_t)probes*sizeof(*routes));RcWeights*weights=malloc((size_t)probes*sizeof(*weights));
    RcCandidate*hits=malloc((size_t)pool*sizeof(*hits));RcSecondary*tails=malloc((size_t)pool*sizeof(*tails));RcNeed*needs=malloc((size_t)pool*2*sizeof(*needs));
    PgCandidate*full=malloc((size_t)rr*2*sizeof(*full));uint32_t*selected=malloc((size_t)rr*4);
    /* Preserve the old top-10 fast path; wider fusion windows need only a
     * bounded result heap, not extra candidate scoring or vector reads. */
    Hit inline_final[10],*final=top_k<=10?inline_final:malloc((size_t)top_k*sizeof(*final));
    RcBatch batch[2]={{0}};int result=-2;uint32_t rn=0,hn=0,nn=0,fn=0;float qn[1024]={0},qr[1024],norm=0,mx=0;int8_t q8[1024];
    if(!routes||!weights||!hits||!tails||!needs||!full||!selected||!final)goto done;
    if(filter&&scf_plan_begin(filter))goto done;
    for(uint32_t d=0;d<x->m.input;d++)norm+=q[d]*q[d];if(!isfinite(norm)||norm<=0)goto done;
    for(uint32_t d=0;d<x->m.D;d++){qn[d]=d<x->m.input?q[d]/sqrtf(norm):0;mx=fmaxf(mx,fabsf(qn[d]));}
    for(uint32_t d=0;d<x->m.input;d++)q8[d]=lrintf(qn[d]*127/(mx+1e-9f));rot_seeded(qn,qr,x->signs,x->m.D);
    for(uint32_t k=0;k<x->m.K;k++)if(!filter||filter->eligible[k])
        pg_offer(routes,&rn,probes,(PgCandidate){k,0,(float)doti8(q8,x->anchors+(size_t)k*x->m.input,x->m.input)});
    qsort(routes,rn,sizeof(*routes),rc_route_cmp);st->route_ms=now_ms()-begin;
    double t=now_ms();for(uint32_t r=0;r<rn;r++)if(x->cells[routes[r].id].count)sc_weights(x,routes[r].id,qn,qr,weights+r);st->score_ms+=now_ms()-t;
    const uint32_t quantization=residual_bits_for(x->m.D);
    if(pages){
        int error=sc_score_prefix_pages(x,pages,filter,routes,rn,weights,hits,&hn,pool,st);
        if(error){result=error;goto done;}
        goto suffix_stage;
    }
    uint32_t next=0;int current=0;sc_prepare(x,routes,rn,&next,batch,0);
    t=now_ms();if(rc_submit(x,batch,x->prefix)||rc_wait(x,batch,0))goto done;st->read_ms+=now_ms()-t;
    while(batch[current].count){
        int other=1-current;sc_prepare(x,routes,rn,&next,batch+other,other);t=now_ms();
        if(batch[other].count&&rc_submit(x,batch+other,x->prefix))goto done;st->read_ms+=now_ms()-t;t=now_ms();
        RcBatch*b=batch+current;uint32_t mask_offsets[RC_WIDTH];
        if(filter&&scf_batch_masks(filter,routes,b,mask_offsets)){result=-6;goto done;}
        for(uint32_t i=0;i<b->count;i++){
            uint32_t r=b->route[i],k=routes[r].id;RcCell*c=x->cells+k;RcWeights*w=weights+r;const RcPrefix*p=(const RcPrefix*)b->data[i];
            if(XXH64(p,(size_t)c->count*sizeof(RcPrefix),k)!=c->checksum){result=-3;goto done;}
            const uint8_t*mask=filter?filter->mask+mask_offsets[i]:NULL;
            int scan=sc_scan_prefix(quantization,x->prefix_scale,x->early_reject,w,p,c->count,mask,r,hits,&hn,pool,st);
            if(scan){result=scan;goto done;}
            st->stage1_reads++;st->stage1_bytes+=b->length[i];if(!filter)st->stage1_scored+=c->count;
        }
        st->score_ms+=now_ms()-t;t=now_ms();if(batch[other].count&&rc_wait(x,batch+other,0))goto done;st->read_ms+=now_ms()-t;current=other;
    }
suffix_stage:
    /* Each shortlisted assignment requests one or two suffix pages; pages are sorted
     * and deduplicated across candidates before any physical read is issued. */
    t=now_ms();qsort(hits,hn,sizeof(*hits),rc_visit_cmp);for(uint32_t i=0;i<hn;i++){
        uint64_t at=x->cells[routes[hits[i].route].id].suffix+(uint64_t)hits[i].position*sizeof(RcSecondary);
        needs[nn++]=(RcNeed){at/4096,i,0};
        if(at%4096+sizeof(RcSecondary)>4096)needs[nn++]=(RcNeed){at/4096+1,i,1};
    }
    qsort(needs,nn,sizeof(*needs),rc_need_cmp);st->score_ms+=now_ms()-t;
    if(x->suffix_io_mode){
        int error=rc_fetch_suffix_optimized(x,routes,hits,tails,needs,nn,st,x->max_run_pages,x->gap_pages,x->suffix_io_mode==2);
        if(error){result=error;goto done;}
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
        int dot=sc_code_dot(quantization,w,code,RC_TOTAL_BITS);
        float score=dot*w->scale*h2f(c->p.gain)+h2f(c->p.beta)*w->qa;
        pg_offer(full,&fn,rr*2,(PgCandidate){tails[i].id,tails[i].offset,score});
    }
    st->stage2_scored=hn;qsort(full,fn,sizeof(*full),rc_route_cmp);uint32_t used=0;
    for(uint32_t i=0;i<fn&&used<rr;i++){int dup=0;for(uint32_t j=0;j<used;j++)if(full[selected[j]].id==full[i].id){dup=1;break;}if(!dup)selected[used++]=i;}
    st->score_ms+=now_ms()-t;t=now_ms();uint32_t finaln=0;
    for(uint32_t first=0;first<used;first+=RC_WIDTH){RcBatch*b=batch;memset(b,0,sizeof(*b));b->count=used-first;if(b->count>RC_WIDTH)b->count=RC_WIDTH;
        for(uint32_t j=0;j<b->count;j++){uint64_t at=full[selected[first+j]].offset;b->offset[j]=at&~UINT64_C(4095);b->length[j]=rc_align(at-b->offset[j]+x->m.input*2);b->data[j]=x->io[0]+j*8192;}
        if(rc_submit(x,b,x->log)||rc_wait(x,b,1))goto done;
        for(uint32_t j=0;j<b->count;j++){PgCandidate*c=full+selected[first+j];uint64_t at=c->offset;const uint16_t*v=(const uint16_t*)(b->data[j]+at-b->offset[j]);float vf[1024];row_f16_padded(v,vf,x->m.input,x->m.D);
            /* Same float16 decoder and SIMD float dot as the frozen engine. */
            float score=dotf(qn,vf,x->m.D);Hit h={score,c->id};
            if(finaln<top_k)heap_push(final,&finaln,h,0);else if(better(h,final[0])){heap_pop(final,&finaln,0);heap_push(final,&finaln,h,0);}st->rerank_bytes+=b->length[j];}
        st->rerank_reads+=b->count;
    }
    qsort(final,finaln,sizeof(Hit),compare);for(uint32_t i=0;i<finaln;i++){out[i]=final[i].id;values[i]=final[i].score;}result=finaln;st->rerank_ms=now_ms()-t;
done:
    if(batch[0].pending||batch[1].pending)rc_abort(x);
    st->total_ms=now_ms()-begin;st->owned_bytes=x->owned+(uint64_t)probes*(sizeof(*routes)+sizeof(*weights))+
        (uint64_t)pool*(sizeof(*hits)+sizeof(*tails)+2*sizeof(*needs))+(uint64_t)rr*(2*sizeof(*full)+4);
    if(filter)st->owned_bytes+=filter->stats->directory_bytes+filter->stats->scratch_bytes;
    if(pages)st->owned_bytes+=sizeof(*pages)+pages->h.page_count*sizeof(uint64_t);
    if(top_k>10){st->owned_bytes+=(uint64_t)top_k*sizeof(*final);free(final);}
    free(routes);free(weights);free(hits);free(tails);free(needs);free(full);free(selected);return result;
}

int sc_query_k(void*ptr,const float*q,uint32_t probes,uint32_t pool,uint32_t rr,uint32_t top_k,uint32_t*out,float*values,RcStats*st){
    return sc_query_impl(ptr,q,probes,pool,rr,top_k,out,values,st,NULL,NULL);
}
int sc_query(void*ptr,const float*q,uint32_t probes,uint32_t pool,uint32_t rr,uint32_t*out,float*values,RcStats*st){
    return sc_query_k(ptr,q,probes,pool,rr,10,out,values,st);
}
int sc_query_filtered(void*ptr,const float*q,uint32_t probes,uint32_t pool,uint32_t rr,
                     void*const*columns,const uint32_t*values,const uint32_t*lengths,uint32_t nfields,
                     uint32_t*out,float*scores,RcStats*stats,ScCategoryStats*cstats){
    if(!cstats)return -1;memset(cstats,0,sizeof(*cstats));
    if(!nfields)return sc_query(ptr,q,probes,pool,rr,out,scores,stats);
    ScCatPlan p={.x=ptr,.n=nfields,.columns=(ScCategory*const*)columns,.values=values,.lengths=lengths,.stats=cstats};
    double begin=now_ms();int result=sc_query_impl(ptr,q,probes,pool,rr,10,out,scores,stats,&p,NULL);scc_plan_clear(&p);
    if(stats)stats->total_ms=now_ms()-begin;return result;
}

int sc_query_filtered_paged(void*ptr,const float*q,uint32_t probes,uint32_t pool,uint32_t rr,
                     void*const*columns,const uint32_t*values,const uint32_t*lengths,uint32_t nfields,
                     uint32_t*out,float*scores,RcStats*stats,ScCategoryStats*cstats,void*pages){
    if(!pages)return -1;
    if(!nfields)return sc_query_filtered(ptr,q,probes,pool,rr,columns,values,lengths,nfields,out,scores,stats,cstats);
    if(!cstats)return -1;memset(cstats,0,sizeof(*cstats));
    ScCatPlan p={.x=ptr,.n=nfields,.columns=(ScCategory*const*)columns,.values=values,.lengths=lengths,.stats=cstats};
    double begin=now_ms();int result=sc_query_impl(ptr,q,probes,pool,rr,10,out,scores,stats,&p,pages);scc_plan_clear(&p);
    if(stats)stats->total_ms=now_ms()-begin;return result;
}

/* Category IN groups and exact ordered ranges are all intersected. Existing
 * categorical entry points and persisted categorical files remain compatible. */
int sc_query_where_k(void*ptr,const float*q,uint32_t probes,uint32_t pool,uint32_t rr,uint32_t top_k,
                   void*const*columns,const uint32_t*values,const uint32_t*lengths,uint32_t nfields,
                   const ScRangePredicate*ranges,uint32_t nranges,
                   uint32_t*out,float*scores,RcStats*stats,ScCategoryStats*cstats,void*pages){
    if(!cstats||nfields>8||nranges>8||nfields+nranges>8||(nranges&&!ranges))return -1;
    memset(cstats,0,sizeof(*cstats));
    if(!nfields&&!nranges)return sc_query_k(ptr,q,probes,pool,rr,top_k,out,scores,stats);
    ScRangePlan ordered={.predicates=ranges,.count=nranges};
    ScCatPlan p={.x=ptr,.n=nfields,.columns=(ScCategory*const*)columns,.values=values,
        .lengths=lengths,.stats=cstats,.range_plan=nranges?&ordered:NULL};
    double begin=now_ms();
    int result=sc_query_impl(ptr,q,probes,pool,rr,top_k,out,scores,stats,&p,pages);scc_plan_clear(&p);
    if(stats)stats->total_ms=now_ms()-begin;return result;
}

/* Exclusions are assignment positions, applied in the same mask as metadata
 * BEFORE the prefix pool and sparse page planner. The caller retains the array
 * for this synchronous call. Empty overlays use the original entry point. */
#define SC_EXCLUDED_MAX (UINT32_C(32)*1024*1024/sizeof(uint64_t))
int sc_query_where_masked_k(void*ptr,const float*q,uint32_t probes,uint32_t pool,uint32_t rr,uint32_t top_k,
                   void*const*columns,const uint32_t*values,const uint32_t*lengths,uint32_t nfields,
                   const ScRangePredicate*ranges,uint32_t nranges,
                   uint32_t*out,float*scores,RcStats*stats,ScCategoryStats*cstats,void*pages,
                   const uint64_t*excluded,uint32_t nexcluded){
    if(!nexcluded)return sc_query_where_k(ptr,q,probes,pool,rr,top_k,columns,values,lengths,nfields,
        ranges,nranges,out,scores,stats,cstats,pages);
    RcIndex*x=ptr;
    if(!x||x->m.magic!=SC_MAGIC||!excluded||nexcluded>SC_EXCLUDED_MAX||!cstats||
       nfields>8||nranges>8||nfields+nranges>8||(nranges&&!ranges))return -1;
    for(uint32_t i=0;i<nexcluded;i++){
        uint64_t v=excluded[i];uint32_t cell=(uint32_t)(v>>32),position=(uint32_t)v;
        if(cell>=x->m.K||position>=x->cells[cell].count||(i&&v<=excluded[i-1]))return -1;
    }
    memset(cstats,0,sizeof(*cstats));ScRangePlan ordered={.predicates=ranges,.count=nranges};
    ScCatPlan p={.x=x,.n=nfields,.columns=(ScCategory*const*)columns,.values=values,
        .lengths=lengths,.stats=cstats,.range_plan=nranges?&ordered:NULL,.excluded=excluded,.nexcluded=nexcluded};
    double begin=now_ms();
    int result=sc_query_impl(ptr,q,probes,pool,rr,top_k,out,scores,stats,&p,pages);scc_plan_clear(&p);
    if(stats)stats->total_ms=now_ms()-begin;return result;
}
int sc_query_where(void*ptr,const float*q,uint32_t probes,uint32_t pool,uint32_t rr,
                   void*const*columns,const uint32_t*values,const uint32_t*lengths,uint32_t nfields,
                   const ScRangePredicate*ranges,uint32_t nranges,
                   uint32_t*out,float*scores,RcStats*stats,ScCategoryStats*cstats,void*pages){
    return sc_query_where_k(ptr,q,probes,pool,rr,10,columns,values,lengths,nfields,
        ranges,nranges,out,scores,stats,cstats,pages);
}

/* The reference uses the public frozen engine and an explicitly prepared
 * context. No fadvise is hidden in either timed query path; the driver controls
 * eviction symmetrically outside its stopwatch. */
typedef struct {AnchorIndex*idx;AnchorQuery*q;uint32_t probes,rr;} ScReference;
void sc_reference_close(void*ptr){
    ScReference*r=ptr;if(!r)return;anchor_query_close(r->q);anchor_index_close(r->idx);free(r);
}
void*sc_reference_open(const char*index,const char*residual,const char*base){
    ScReference*r=calloc(1,sizeof(*r));if(!r)return NULL;
    r->idx=sc_source_open(index,residual,base);if(!r->idx){free(r);return NULL;}return r;
}
int sc_reference_prepare(void*ptr,uint32_t probes,uint32_t rr){
    ScReference*r=ptr;if(!r||!probes||probes>(uint32_t)r->idx->meta.K||rr<10||rr>1000000)return -1;
    if(r->q&&r->probes==probes&&r->rr==rr)return 0;
    anchor_query_close(r->q);r->q=NULL;r->probes=r->rr=0;
    r->q=anchor_query_create(r->idx,probes,rr,1,UINT64_C(2147483648),NULL,0);
    if(!r->q||anchor_query_residual_io(r->q,64,1,1)){anchor_query_close(r->q);r->q=NULL;return -1;}
    /* Allocate the same two 8 MiB buffers as normal queries before timing.
     * residual_buffers will enlarge them only if a selected cell requires it. */
    r->q->res_capacity=RC_BUFFER;
    if(posix_memalign((void**)&r->q->res_buffer[0],4096,RC_BUFFER)||
       posix_memalign((void**)&r->q->res_buffer[1],4096,RC_BUFFER)){
        anchor_query_close(r->q);r->q=NULL;return -1;
    }
    r->probes=probes;r->rr=rr;return 0;
}
int sc_reference_query(void*ptr,const float*q,uint32_t probes,uint32_t rr,uint32_t*out,float*values,RcStats*st){
    ScReference*r=ptr;if(!r||!r->q||!q||!out||!values||!st||r->probes!=probes||r->rr!=rr)return -1;
    double begin=now_ms();memset(st,0,sizeof(*st));
    /* Native rerank writes precisely the first nf lengths. Clearing them gives
     * exact request accounting without rerunning its quadratic deduplication. */
    memset(r->q->read_len,0,(size_t)rr*sizeof(*r->q->read_len));
    AnchorStats a={0};int n=anchor_query_search(r->q,q,10,out,values,&a);
    st->total_ms=a.total_ms;st->route_ms=a.anchor_ms;st->read_ms=a.io_ms;st->score_ms=a.score_ms;st->rerank_ms=a.rerank_ms;
    st->stage1_bytes=a.bytes;st->stage1_scored=a.entries;
    if(n<0)return n;
    for(uint32_t j=0;j<probes;j++){
        uint32_t k=r->q->cand[j].id;
        if(r->idx->offs[k+1]>r->idx->offs[k])st->stage1_reads++;
    }
    for(uint32_t j=0;j<rr&&r->q->read_len[j];j++){
        st->rerank_reads++;st->rerank_bytes+=r->q->read_len[j];
    }
    /* owned_bytes stays zero: native per-context allocation is not exposed.
     * total_ms includes wrapper bookkeeping; component times remain native. */
    st->total_ms=now_ms()-begin;
    return n;
}
