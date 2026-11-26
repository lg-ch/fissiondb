/* Immutable, cell-aligned categorical columns for the static cascade.
 * Adapted from the production categorical column codec. Payloads and category
 * postings stay on disk; searches retain only cell/value directories and a
 * bounded batch mask. Raw uint32 input uses UINT32_MAX for missing values.
 * This format has its own fingerprint and cannot be opened on the live engine.
 */
#include <sys/mman.h>
#ifndef SC_CATEGORY_PROFILE
#define SC_CATEGORY_PROFILE 0
#endif
/* Diagnostic builds only: wall/thread-CPU nanoseconds for plan, IO,
 * checksum/palette validation, predicate decoding, and final mask counting.
 * Production builds compile all timing calls away. Same-thread getter. */
#if SC_CATEGORY_PROFILE
typedef struct {uint64_t wall,cpu;} ScCatStamp;
static _Thread_local uint64_t scc_profile_values[10];
static ScCatStamp scc_profile_stamp(void){struct timespec w,c;clock_gettime(CLOCK_MONOTONIC,&w);clock_gettime(CLOCK_THREAD_CPUTIME_ID,&c);return(ScCatStamp){(uint64_t)w.tv_sec*1000000000+w.tv_nsec,(uint64_t)c.tv_sec*1000000000+c.tv_nsec};}
static void scc_profile_add(unsigned slot,ScCatStamp start){ScCatStamp end=scc_profile_stamp();scc_profile_values[slot*2]+=end.wall-start.wall;scc_profile_values[slot*2+1]+=end.cpu-start.cpu;}
#define SCC_PROFILE_BEGIN(name) ScCatStamp name=scc_profile_stamp()
#define SCC_PROFILE_END(slot,name) scc_profile_add(slot,name)
#define SCC_PROFILE_RESET() memset(scc_profile_values,0,sizeof(scc_profile_values))
void sc_category_profile(uint64_t out[10]){if(out)memcpy(out,scc_profile_values,sizeof(scc_profile_values));}
#else
#define SCC_PROFILE_BEGIN(name) ((void)0)
#define SCC_PROFILE_END(slot,name) ((void)0)
#define SCC_PROFILE_RESET() ((void)0)
void sc_category_profile(uint64_t out[10]){if(out)memset(out,0,10*sizeof(*out));}
#endif
#define SC_CAT_MAGIC UINT64_C(0x3154414353434946)
#define SC_CAT_DENSE UINT32_C(0x80000000)
typedef struct {uint64_t magic,version,fingerprint,N,K,C,bytes,checksum,reserved;} ScCatHeader;
typedef struct {uint64_t offset;uint32_t bytes,count,palette,bits;uint64_t checksum;} ScCatCell;
typedef struct {uint64_t offset;uint32_t count,checksum;} ScCatValue;
typedef struct {RcIndex*owner;int fd,direct_fd;ScCatHeader h;ScCatCell*cells;ScCatValue*values;} ScCategory;
typedef struct {
    uint64_t directory_bytes,scratch_bytes,metadata_reads,metadata_bytes;
    uint64_t eligible_cells,matched_assignments,decoded_assignments,metadata_ns;
} ScCategoryStats;
typedef struct {
    RcIndex*x;uint32_t n;ScCategory*const*columns;const uint32_t*values,*lengths;
    uint32_t*sorted,*posting,starts[8],counts[8];uint8_t*eligible,*field,*mask,*payload,*lookup;
    size_t mask_capacity,payload_capacity,lookup_capacity;struct io_uring ring;int ring_ready,scalar;
    void*range_plan; /* Optional bounded ordered predicates; no document bitmap. */
    const uint64_t*excluded;uint32_t nexcluded; /* Sorted (cell << 32) | slot. */
    ScCategoryStats*stats;uint64_t initial_scratch;
} ScCatPlan;
_Static_assert(sizeof(ScCatHeader)==72&&sizeof(ScCatCell)==32&&sizeof(ScCatValue)==16,"static categorical layout");
static int scc_u32_cmp(const void*a,const void*b){uint32_t x=*(const uint32_t*)a,y=*(const uint32_t*)b;return(x>y)-(x<y);}
static unsigned scc_bits(uint32_t n){unsigned b=0;for(uint32_t v=n-1;v;v>>=1)b++;return b;}
static uint32_t scc_unpack(const uint8_t*p,uint32_t i,unsigned bits){if(!bits)return 0;uint32_t v;uint64_t bit=(uint64_t)i*bits;memcpy(&v,p+(bit>>3),4);return(v>>(bit&7))&((1u<<bits)-1);}
static uint64_t scc_post_bytes(const ScCatValue*v,uint64_t K){return v->count&SC_CAT_DENSE?(K+7)/8:(uint64_t)v->count*4;}
static uint64_t scc_fingerprint(const RcIndex*x){
    uint64_t h=XXH64(&x->m,sizeof(x->m),SC_CAT_MAGIC);
    h=XXH64(x->cells,x->m.K*sizeof(RcCell),h);
    h=XXH64(x->anchors,x->m.K*x->m.input,h);
    return XXH64(x->checksums,x->m.suffix_bytes/4096*8,h);
}
static uint64_t scc_checksum(ScCatHeader h,const ScCatCell*c,const ScCatValue*v){h.checksum=0;uint64_t z=XXH64(&h,sizeof(h),0);z=XXH64(c,h.K*sizeof(*c),z);return XXH64(v,h.C*sizeof(*v),z);}
static uint64_t scc_resident(const ScCategory*c){return sizeof(*c)+c->h.K*sizeof(ScCatCell)+c->h.C*sizeof(ScCatValue);}
static int scc_decode(const ScCategory*c,uint32_t k,const uint8_t*p,uint32_t j,uint32_t*out){
    const ScCatCell*d=c->cells+k;uint32_t v=scc_unpack(p+d->palette*4,j,d->bits);
    if(d->palette){if(v>=d->palette)return -1;memcpy(&v,p+(size_t)v*4,4);}if(v>c->h.C)return -1;*out=v;return 0;
}
#include "static_category_decode.inc"
void sc_category_close(void*ptr){ScCategory*c=ptr;if(!c)return;if(c->fd>=0)close(c->fd);if(c->direct_fd>=0)close(c->direct_fd);free(c->cells);free(c->values);free(c);}
int sc_category_info(void*ptr,uint64_t out[6]){ScCategory*c=ptr;if(!c||!out||c->h.magic!=SC_CAT_MAGIC)return -1;out[0]=c->h.N;out[1]=c->h.K;out[2]=c->h.C;out[3]=c->h.bytes;out[4]=scc_resident(c);out[5]=c->direct_fd>=0;return 0;}
void*sc_category_open(void*index,const char*path){
    RcIndex*x=index;if(!x||x->m.magic!=SC_MAGIC||!path)return NULL;
    ScCategory*c=calloc(1,sizeof(*c));if(!c)return NULL;c->fd=c->direct_fd=-1;c->owner=sc_owner(x);
    struct stat st;c->fd=open(path,O_RDONLY|O_CLOEXEC);
    if(c->fd<0||fstat(c->fd,&st)||pg_read(c->fd,&c->h,sizeof(c->h),0))goto bad;
    ScCatHeader*h=&c->h;
    if(h->magic!=SC_CAT_MAGIC||h->version!=1||h->reserved||!h->C||h->C>1000000||h->K!=x->m.K||h->K>=SC_CAT_DENSE||h->N!=x->m.N||
       h->fingerprint!=scc_fingerprint(x)||h->bytes!=(uint64_t)st.st_size||h->bytes<sizeof(*h)+h->K*sizeof(ScCatCell)+h->C*sizeof(ScCatValue))goto bad;
    c->cells=malloc(h->K*sizeof(ScCatCell));c->values=malloc(h->C*sizeof(ScCatValue));
    if(!c->cells||!c->values||pg_read(c->fd,c->cells,h->K*sizeof(ScCatCell),sizeof(*h))||
       pg_read(c->fd,c->values,h->C*sizeof(ScCatValue),sizeof(*h)+h->K*sizeof(ScCatCell))||scc_checksum(*h,c->cells,c->values)!=h->checksum)goto bad;
    uint64_t end=sizeof(*h)+h->K*sizeof(ScCatCell)+h->C*sizeof(ScCatValue);
    for(uint32_t k=0;k<h->K;k++){
        ScCatCell*d=c->cells+k;uint64_t size=(uint64_t)d->palette*4+((uint64_t)d->count*d->bits+7)/8+8;
        if(d->count!=x->cells[k].count||d->bits>20||d->palette>h->C+1||d->palette>d->count||size!=d->bytes||d->offset!=end||
           end>h->bytes||size>h->bytes-end||(d->palette&&d->bits!=scc_bits(d->palette))||(!d->palette&&d->bits!=scc_bits(h->C+1)))goto bad;
        end+=size;
    }
    for(uint32_t v=0;v<h->C;v++){
        ScCatValue*d=c->values+v;uint64_t size=scc_post_bytes(d,h->K);
        if((d->count&~SC_CAT_DENSE)>h->K||d->offset!=end||end>h->bytes||size>h->bytes-end)goto bad;end+=size;
    }
    if(end!=h->bytes)goto bad;
    if(getenv("FISSIONDB_CATEGORY_DIRECT")&&!getenv("FISSIONDB_CATEGORY_BUFFERED")){
        c->direct_fd=open(path,O_RDONLY|O_CLOEXEC|O_DIRECT);if(c->direct_fd<0)goto bad;
    }
    return c;
bad:sc_category_close(c);return NULL;
}

/* Build uses reclaimable input/output mappings only for conversion, and a
 * bounded maximum-cell buffer. Search never maps the document column. */
int sc_category_build(void*index,const char*input,const char*output,uint32_t cardinality){
    RcIndex*x=index;if(!x||x->m.magic!=SC_MAGIC||!input||!output||!cardinality||cardinality>1000000||x->m.K>=SC_CAT_DENSE)return -1;
    struct stat destination;if(!lstat(output,&destination)){errno=EEXIST;return -1;}if(errno!=ENOENT)return -1;
    int in=-1,out=-1,rc=-1;uint32_t*source=MAP_FAILED;uint8_t*mapped=MAP_FAILED,*records=NULL,*payload=NULL;
    uint32_t*codes=NULL,*sorted=NULL,*cursor=NULL;ScCatCell*dirs=NULL;ScCatValue*values=NULL;char*tmp=NULL;
    struct stat before,after,ps,ss,psafter,ssafter;size_t source_bytes=0,mapped_bytes=0;uint64_t end=0;
    in=open(input,O_RDONLY|O_CLOEXEC);if(in<0||fstat(in,&before)||(uint64_t)before.st_size!=x->m.N*4||
        fstat(x->prefix,&ps)||fstat(x->suffix,&ss))goto done;
    source_bytes=before.st_size;if(source_bytes){source=mmap(NULL,source_bytes,PROT_READ,MAP_PRIVATE,in,0);if(source==MAP_FAILED)goto done;}
    for(uint64_t i=0;i<x->m.N;i++)if(source[i]!=UINT32_MAX&&source[i]>=cardinality)goto done;
    ScCatHeader h={.magic=SC_CAT_MAGIC,.version=1,.fingerprint=scc_fingerprint(x),.N=x->m.N,.K=x->m.K,.C=cardinality};
    dirs=calloc(h.K,sizeof(*dirs));values=calloc(cardinality,sizeof(*values));cursor=calloc(cardinality,4);
    uint32_t maximum=0;for(uint32_t k=0;k<h.K;k++)if(x->cells[k].count>maximum)maximum=x->cells[k].count;
    codes=malloc((size_t)(maximum+1)*4);sorted=malloc((size_t)(maximum+1)*4);
    if(posix_memalign((void**)&records,4096,rc_align((uint64_t)(maximum+1)*sizeof(RcSecondary))))goto done;
    payload=calloc(1,(size_t)(maximum+1)*8+8);
    if(!dirs||!values||!cursor||!codes||!sorted||!payload||asprintf(&tmp,"%s.tmp.XXXXXX",output)<0)goto done;
    out=mkstemp(tmp);if(out<0)goto done;
    end=sizeof(h)+h.K*sizeof(*dirs)+(uint64_t)cardinality*sizeof(*values);
    for(uint32_t k=0;k<h.K;k++){
        const RcCell*cell=x->cells+k;uint32_t n=cell->count;uint64_t bytes=rc_align((uint64_t)n*sizeof(RcSecondary));
        if(n&&pg_read(x->suffix,records,bytes,cell->suffix))goto done;
        for(uint64_t off=0;off<bytes;off+=4096)if(XXH64(records+off,4096,(cell->suffix+off)/4096)!=x->checksums[(cell->suffix+off)/4096])goto done;
        for(uint32_t j=0;j<n;j++){
            const RcSecondary*r=(const RcSecondary*)records+j;if(r->id>=h.N||r->offset!=8+(uint64_t)r->id*x->m.input*2)goto done;
            codes[j]=sorted[j]=source[r->id]==UINT32_MAX?cardinality:source[r->id];
        }
        qsort(sorted,n,4,scc_u32_cmp);uint32_t unique=0;
        for(uint32_t j=0;j<n;j++)if(!unique||sorted[j]!=sorted[unique-1])sorted[unique++]=sorted[j];
        for(uint32_t j=0;j<unique;j++)if(sorted[j]<cardinality)values[sorted[j]].count++;
        unsigned bits=scc_bits(cardinality+1),local=unique?scc_bits(unique):0;
        uint32_t palette=unique&&unique*4+((uint64_t)n*local+7)/8<((uint64_t)n*bits+7)/8?unique:0;if(palette)bits=local;
        size_t size=palette*4+((uint64_t)n*bits+7)/8+8;memset(payload,0,size);if(palette)memcpy(payload,sorted,palette*4);
        for(uint32_t j=0;j<n;j++){
            uint32_t v=codes[j];if(palette){uint32_t*p=bsearch(&v,sorted,unique,4,scc_u32_cmp);if(!p)goto done;v=p-sorted;}
            uint64_t bit=(uint64_t)j*bits,z=(uint64_t)v<<(bit&7);size_t at=palette*4+(bit>>3);
            for(unsigned b=0;b<4;b++)payload[at+b]|=(uint8_t)(z>>(b*8));
        }
        dirs[k]=(ScCatCell){end,size,n,palette,bits,XXH64(payload,size,k)};
        if(pg_write(out,payload,size,end))goto done;end+=size;
    }
    for(uint32_t v=0;v<cardinality;v++){if((uint64_t)values[v].count*4>(h.K+7)/8)values[v].count|=SC_CAT_DENSE;values[v].offset=end;end+=scc_post_bytes(values+v,h.K);}
    if(source!=MAP_FAILED){munmap(source,source_bytes);source=MAP_FAILED;}
    if(end>SIZE_MAX||end>INT64_MAX||ftruncate(out,end))goto done;
    mapped_bytes=end;mapped=mmap(NULL,end,PROT_READ|PROT_WRITE,MAP_SHARED,out,0);if(mapped==MAP_FAILED)goto done;
    for(uint32_t k=0;k<h.K;k++){
        ScCatCell*d=dirs+k;const uint8_t*p=mapped+d->offset;
        for(uint32_t j=0;j<d->count;j++){uint32_t v=scc_unpack(p+d->palette*4,j,d->bits);if(d->palette)memcpy(&v,p+v*4,4);sorted[j]=v;}
        qsort(sorted,d->count,4,scc_u32_cmp);
        for(uint32_t j=0;j<d->count;j++)if(sorted[j]<cardinality&&(!j||sorted[j]!=sorted[j-1])){
            uint32_t v=sorted[j];if(cursor[v]>=(values[v].count&~SC_CAT_DENSE))goto done;
            if(values[v].count&SC_CAT_DENSE)mapped[values[v].offset+(k>>3)]|=(uint8_t)(1u<<(k&7));
            else memcpy(mapped+values[v].offset+(uint64_t)cursor[v]*4,&k,4);cursor[v]++;
        }
    }
    for(uint32_t v=0;v<cardinality;v++)values[v].checksum=XXH32(mapped+values[v].offset,scc_post_bytes(values+v,h.K),v);
    h.bytes=end;h.checksum=scc_checksum(h,dirs,values);memcpy(mapped,&h,sizeof(h));memcpy(mapped+sizeof(h),dirs,h.K*sizeof(*dirs));
    memcpy(mapped+sizeof(h)+h.K*sizeof(*dirs),values,cardinality*sizeof(*values));
    if(msync(mapped,end,MS_SYNC)||fsync(out)||fstat(in,&after)||!sc_same_stat(&before,&after)||
       fstat(x->prefix,&psafter)||!sc_same_stat(&ps,&psafter)||fstat(x->suffix,&ssafter)||!sc_same_stat(&ss,&ssafter))goto done;
    /* link publishes without replacing any existing destination. */
    if(link(tmp,output))goto done;
    char*parent=strdup(output);if(!parent)goto done;char*slash=strrchr(parent,'/');
    if(slash){if(slash==parent)slash[1]=0;else *slash=0;}else strcpy(parent,".");
    int parentfd=open(parent,O_RDONLY|O_DIRECTORY|O_CLOEXEC);free(parent);if(parentfd<0)goto done;
    int synced=fsync(parentfd);close(parentfd);if(synced)goto done;rc=0;
done:
    if(mapped!=MAP_FAILED)munmap(mapped,mapped_bytes);if(source!=MAP_FAILED)munmap(source,source_bytes);
    if(in>=0)close(in);if(out>=0)close(out);if(tmp){unlink(tmp);free(tmp);}
    free(dirs);free(values);free(cursor);free(codes);free(sorted);free(records);free(payload);return rc;
}

static void scc_plan_clear(ScCatPlan*p){if(!p)return;if(p->ring_ready)io_uring_queue_exit(&p->ring);free(p->sorted);free(p->posting);free(p->eligible);free(p->field);free(p->mask);free(p->payload);free(p->lookup);}
static int scc_plan_begin(ScCatPlan*p){
    SCC_PROFILE_RESET();SCC_PROFILE_BEGIN(profile_plan);
    double begin=now_ms();RcIndex*x=p->x;uint32_t K=x->m.K,total=0;
    const char*scalar=getenv("FISSIONDB_CATEGORY_SCALAR");p->scalar=scalar&&strcmp(scalar,"0")!=0;
    if((!p->n&&!p->range_plan&&!p->nexcluded)||p->n>8||(p->n&&(!p->columns||!p->lengths))||!p->stats)return -1;
    for(uint32_t f=0;f<p->n;f++){
        ScCategory*c=p->columns[f];if(!c||c->owner!=sc_owner(x)||c->h.magic!=SC_CAT_MAGIC||p->lengths[f]>65536||total>65536-p->lengths[f])return -1;
        p->stats->directory_bytes+=scc_resident(c);p->starts[f]=total;total+=p->lengths[f];
    }
    if(total&&!p->values)return -1;
    p->sorted=malloc((size_t)(total?total:1)*4);p->posting=malloc((size_t)K*4+8);p->eligible=malloc(K);p->field=malloc(K);
    if(!p->sorted||!p->posting||!p->eligible||!p->field)return -1;
    p->initial_scratch=sizeof(*p)+(uint64_t)(total?total:1)*4+(uint64_t)K*6+8;
    p->stats->scratch_bytes=p->initial_scratch;memset(p->eligible,1,K);
    for(uint32_t f=0;f<p->n;f++){
        ScCategory*c=p->columns[f];uint32_t start=p->starts[f],n=p->lengths[f];if(n)memcpy(p->sorted+start,p->values+start,(size_t)n*4);
        qsort(p->sorted+start,n,4,scc_u32_cmp);uint32_t unique=0;
        for(uint32_t j=0;j<n;j++)if(p->sorted[start+j]<c->h.C&&(!unique||p->sorted[start+j]!=p->sorted[start+unique-1]))p->sorted[start+unique++]=p->sorted[start+j];
        p->counts[f]=unique;memset(p->field,0,K);
        for(uint32_t j=0;j<unique;j++){
            uint32_t v=p->sorted[start+j];ScCatValue*d=c->values+v;uint64_t bytes=scc_post_bytes(d,K);
            if(bytes){if(pg_read(c->fd,p->posting,bytes,d->offset))return -1;p->stats->metadata_reads++;p->stats->metadata_bytes+=bytes;}
            if(XXH32(p->posting,bytes,v)!=d->checksum)return -1;
            if(d->count&SC_CAT_DENSE){
                const uint8_t*b=(const uint8_t*)p->posting;uint32_t count=0,k=0;
                for(;k+8<=K;k+=8){uint64_t current;memcpy(&current,p->field+k,8);current|=scc_expand_bits(b[k/8]);memcpy(p->field+k,&current,8);count+=(uint32_t)__builtin_popcount(b[k/8]);}
                for(;k<K;k++){uint8_t bit=(b[k>>3]>>(k&7))&1;p->field[k]|=bit;count+=bit;}
                if(count!=(d->count&~SC_CAT_DENSE))return -1;
            }
            else for(uint32_t z=0;z<d->count;z++){if(p->posting[z]>=K||(z&&p->posting[z]<=p->posting[z-1]))return -1;p->field[p->posting[z]]=1;}
        }
        for(uint32_t k=0;k<K;k++)p->eligible[k]&=p->field[k];
    }
    uint64_t eligible=0;for(uint32_t k=0;k<K;k++)eligible+=p->eligible[k];p->stats->eligible_cells+=eligible;
    p->stats->metadata_ns+=(uint64_t)((now_ms()-begin)*1e6);SCC_PROFILE_END(0,profile_plan);return 0;
}
/* One metadata queue per query, drained before mask access or buffer release.
 * The next vector-code batch can remain in flight while metadata is decoded. */
static int scc_batch_masks(ScCatPlan*p,const PgCandidate*routes,const RcBatch*b,uint32_t mask_offsets[RC_WIDTH]){
    double begin=now_ms();size_t total=0;for(uint32_t i=0;i<b->count;i++){mask_offsets[i]=total;total+=p->x->cells[routes[b->route[i]].id].count;}
    if(total>p->mask_capacity){void*m=realloc(p->mask,total?total:1);if(!m)return -1;p->mask=m;p->mask_capacity=total;}
    memset(p->mask,1,total);if(!p->ring_ready){if(io_uring_queue_init(RC_WIDTH,&p->ring,0))return -1;p->ring_ready=1;}
    for(uint32_t f=0;f<p->n;f++){
        ScCategory*c=p->columns[f];size_t offsets[RC_WIDTH],inner[RC_WIDTH],lengths[RC_WIDTH],expected[RC_WIDTH],bytes=0;uint64_t file_offsets[RC_WIDTH];
        int direct=c->direct_fd>=0;
        for(uint32_t i=0;i<b->count;i++){
            uint32_t k=routes[b->route[i]].id;ScCatCell*d=c->cells+k;
            offsets[i]=bytes;file_offsets[i]=direct?d->offset&~UINT64_C(4095):d->offset;inner[i]=d->offset-file_offsets[i];
            lengths[i]=direct?rc_align(inner[i]+d->bytes):d->bytes;expected[i]=lengths[i];
            /* Direct reads of the final unpadded filesystem block can be short. */
            if(file_offsets[i]+expected[i]>c->h.bytes)expected[i]=c->h.bytes-file_offsets[i];bytes+=lengths[i];
        }
        if(bytes>p->payload_capacity){uint8_t*m=NULL;if(posix_memalign((void**)&m,4096,bytes?bytes:4096))return -1;free(p->payload);p->payload=m;p->payload_capacity=bytes;}
        p->stats->scratch_bytes=p->initial_scratch+p->mask_capacity+p->payload_capacity;
        SCC_PROFILE_BEGIN(profile_io);
        for(uint32_t i=0;i<b->count;i++){
            struct io_uring_sqe*sqe=io_uring_get_sqe(&p->ring);if(!sqe)return -1;
            io_uring_prep_read(sqe,direct?c->direct_fd:c->fd,p->payload+offsets[i],lengths[i],file_offsets[i]);io_uring_sqe_set_data64(sqe,i);
        }
        uint32_t submitted=0;while(submitted<b->count){int ret=io_uring_submit(&p->ring);if(ret==-EINTR)continue;if(ret<=0){io_uring_queue_exit(&p->ring);p->ring_ready=0;return -1;}submitted+=(uint32_t)ret;}
        int failed=0;for(uint32_t i=0;i<b->count;i++){
            struct io_uring_cqe*cqe=NULL;int ret;do{ret=io_uring_wait_cqe(&p->ring,&cqe);}while(ret==-EINTR);
            if(ret||!cqe){io_uring_queue_exit(&p->ring);p->ring_ready=0;return -1;}
            uint64_t slot=io_uring_cqe_get_data64(cqe);if(slot>=b->count||cqe->res<0||(size_t)cqe->res!=expected[slot])failed=1;
            io_uring_cqe_seen(&p->ring,cqe);
        }
        p->stats->metadata_reads+=b->count;p->stats->metadata_bytes+=bytes;if(failed)return -1;
        SCC_PROFILE_END(1,profile_io);
        for(uint32_t i=0;i<b->count;i++){
            uint32_t k=routes[b->route[i]].id;ScCatCell*d=c->cells+k;const uint8_t*data=p->payload+offsets[i]+inner[i];
            SCC_PROFILE_BEGIN(profile_check);
            if(XXH64(data,d->bytes,k)!=d->checksum)return -1;
            SCC_PROFILE_END(2,profile_check);SCC_PROFILE_BEGIN(profile_decode);
            if(scc_apply_mask(p,c,k,data,p->mask+mask_offsets[i],f))return -1;
            p->stats->scratch_bytes=p->initial_scratch+p->mask_capacity+p->payload_capacity+p->lookup_capacity;
            SCC_PROFILE_END(3,profile_decode);
        }
    }
    SCC_PROFILE_BEGIN(profile_count);
    uint64_t matched=0;for(size_t j=0;j<total;j++)matched+=p->mask[j];
    p->stats->decoded_assignments+=total;p->stats->matched_assignments+=matched;
    SCC_PROFILE_END(4,profile_count);
    p->stats->metadata_ns+=(uint64_t)((now_ms()-begin)*1e6);return 0;
}
