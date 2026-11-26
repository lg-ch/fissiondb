/* Immutable exact scalar columns for the static cascade. Only the cell
 * directory lives in RAM. Payloads preserve the original assignment order:
 * a presence bitmap padded to eight bytes, followed by count sortable u64
 * keys. Missing is independent of every numeric value, including INT64_MIN.
 * Version 1 is little endian, like the source static cascade.
 */
#define SC_RANGE_MAGIC UINT64_C(0x31474e4152435346)
#define SC_RANGE_SIGN UINT64_C(0x8000000000000000)
#define SC_RANGE_EXP UINT64_C(0x7ff0000000000000)
enum { SC_RANGE_I64=1, SC_RANGE_F64=2, SC_RANGE_TIMESTAMP=3 };
enum { SC_RANGE_LO=1, SC_RANGE_HI=2, SC_RANGE_LO_INC=4, SC_RANGE_HI_INC=8 };
typedef struct {
    uint64_t magic,version,fingerprint,N,K,kind,bytes,checksum,reserved;
} ScRangeHeader;
typedef struct {
    uint64_t offset,lo,hi,checksum;
    uint32_t count,present,bytes,reserved;
} ScRangeCell;
typedef struct {
    RcIndex*owner;int fd,direct_fd;ScRangeHeader h;ScRangeCell*cells;
} ScRange;
/* ABI endpoints are the original i64/f64 bit patterns, not sortable keys. */
typedef struct {
    void*column;uint64_t lower,upper;uint32_t flags,reserved;
} ScRangePredicate;
typedef struct {
    ScRange*column;uint64_t lower,upper;uint32_t flags,empty;
} ScRangeCompiled;
typedef struct {
    const ScRangePredicate*predicates;uint32_t count;
    ScRangeCompiled compiled[8];
} ScRangePlan;
_Static_assert(sizeof(ScRangeHeader)==72&&sizeof(ScRangeCell)==48&&
               sizeof(ScRangePredicate)==32,"static range layout");

static int sr_little_endian(void){const uint16_t v=1;return *(const uint8_t*)&v==1;}
static uint64_t sr_bitmap_bytes(uint32_t n){return (((uint64_t)n+7)/8+7)&~UINT64_C(7);}
static uint64_t sr_payload_bytes(uint32_t n){return sr_bitmap_bytes(n)+(uint64_t)n*8;}
static int sr_key(uint32_t kind,uint64_t raw,uint64_t*out){
    if(kind==SC_RANGE_I64||kind==SC_RANGE_TIMESTAMP){*out=raw^SC_RANGE_SIGN;return 0;}
    if(kind!=SC_RANGE_F64||(raw&SC_RANGE_EXP)==SC_RANGE_EXP)return -1;
    if((raw&~SC_RANGE_SIGN)==0)raw=0; /* -0 and +0 compare equal. */
    *out=raw&SC_RANGE_SIGN?~raw:raw^SC_RANGE_SIGN;return 0;
}
static int sr_valid_key(uint32_t kind,uint64_t key){
    if(kind!=SC_RANGE_F64)return kind==SC_RANGE_I64||kind==SC_RANGE_TIMESTAMP;
    uint64_t raw=key&SC_RANGE_SIGN?key^SC_RANGE_SIGN:~key,canonical;
    return !sr_key(kind,raw,&canonical)&&key==canonical;
}
static uint64_t sr_checksum(ScRangeHeader h,const ScRangeCell*c){
    h.checksum=0;return XXH64(c,(size_t)h.K*sizeof(*c),XXH64(&h,sizeof(h),0));
}
static uint64_t sr_resident(const ScRange*c){return sizeof(*c)+c->h.K*sizeof(*c->cells);}
void sc_range_close(void*ptr){
    ScRange*c=ptr;if(!c)return;
    if(c->fd>=0)close(c->fd);if(c->direct_fd>=0)close(c->direct_fd);free(c->cells);free(c);
}
int sc_range_info(void*ptr,uint64_t out[6]){
    ScRange*c=ptr;if(!c||!out||c->h.magic!=SC_RANGE_MAGIC)return -1;
    out[0]=c->h.N;out[1]=c->h.K;out[2]=c->h.kind;out[3]=c->h.bytes;
    out[4]=sr_resident(c);out[5]=c->direct_fd>=0;return 0;
}
void*sc_range_open(void*index,const char*path){
    RcIndex*x=index;if(!x||x->m.magic!=SC_MAGIC||!path||!sr_little_endian())return NULL;
    ScRange*c=calloc(1,sizeof(*c));if(!c)return NULL;c->fd=c->direct_fd=-1;c->owner=sc_owner(x);
    struct stat before,after;c->fd=open(path,O_RDONLY|O_CLOEXEC);
    if(c->fd<0||fstat(c->fd,&before)||pg_read(c->fd,&c->h,sizeof(c->h),0))goto bad;
    ScRangeHeader*h=&c->h;
    if(h->magic!=SC_RANGE_MAGIC||h->version!=1||h->reserved||h->kind<1||h->kind>3||
       h->N!=x->m.N||h->K!=x->m.K||h->K>SIZE_MAX/sizeof(ScRangeCell)||
       h->fingerprint!=scc_fingerprint(x)||h->bytes!=(uint64_t)before.st_size||
       h->K>(UINT64_MAX-sizeof(*h))/sizeof(ScRangeCell)||
       h->bytes<sizeof(*h)+h->K*sizeof(ScRangeCell))goto bad;
    c->cells=malloc((size_t)h->K*sizeof(*c->cells));
    if(!c->cells||pg_read(c->fd,c->cells,(size_t)h->K*sizeof(*c->cells),sizeof(*h))||
       sr_checksum(*h,c->cells)!=h->checksum)goto bad;
    uint64_t end=sizeof(*h)+h->K*sizeof(*c->cells);
    for(uint32_t k=0;k<h->K;k++){
        ScRangeCell*d=c->cells+k;uint64_t size=sr_payload_bytes(d->count);
        if(d->reserved||d->count!=x->cells[k].count||d->present>d->count||
           d->bytes!=size||d->offset!=end||end>h->bytes||size>h->bytes-end)goto bad;
        if(d->present){if(d->lo>d->hi||!sr_valid_key(h->kind,d->lo)||!sr_valid_key(h->kind,d->hi))goto bad;}
        else if(d->lo!=UINT64_MAX||d->hi!=0)goto bad;
        end+=size;
    }
    if(end!=h->bytes||fstat(c->fd,&after)||!sc_same_stat(&before,&after))goto bad;
    if(getenv("FISSIONDB_CATEGORY_DIRECT")&&!getenv("FISSIONDB_CATEGORY_BUFFERED")){
        c->direct_fd=open(path,O_RDONLY|O_CLOEXEC|O_DIRECT);
        if(c->direct_fd<0||fstat(c->direct_fd,&after)||!sc_same_stat(&before,&after))goto bad;
    }
    return c;
bad:sc_range_close(c);return NULL;
}

/* Discard conversion mappings regularly: at most 16K random document accesses
 * per interval, reduced on hosts with large pages to cap touched input pages
 * at 128 MiB. This bounds resident mappings, not the cost of page faults.
 * Kernel file cache remains reclaimable under the caller's memory cgroup.
 */
static int sr_release_input(const uint8_t*source,size_t source_bytes,
                             const uint8_t*valid,size_t valid_bytes){
    if(source!=MAP_FAILED&&source_bytes&&madvise((void*)source,source_bytes,MADV_DONTNEED))return -1;
    if(valid!=MAP_FAILED&&valid_bytes&&madvise((void*)valid,valid_bytes,MADV_DONTNEED))return -1;
    return 0;
}

/* Optional import-only dictionary. The persisted sidecar is unchanged.
 * Budget: <=256 MiB file-backed ordinals, 65535*8 B dictionary, and 131072*4 B
 * hash slots (freed before gather). UINT16_MAX marks missing; every other
 * ordinal identifies the exact sortable 64-bit key, without quantization.
 * The temporary file is unlinked immediately and is never a source file.
 */
#define SC_RANGE_IMPORT_KEYS 65535u
#define SC_RANGE_IMPORT_SLOTS 131072u
#define SC_RANGE_IMPORT_BYTES (UINT64_C(256)*1024*1024)
typedef struct {
    int fd;uint16_t*codes;size_t bytes;uint64_t*dict;uint32_t*table,count;
} ScRangeImport;
static void sr_import_clear(ScRangeImport*p){
    if(p->codes!=MAP_FAILED)munmap(p->codes,p->bytes);
    if(p->fd>=0)close(p->fd);free(p->dict);free(p->table);
    *p=(ScRangeImport){.fd=-1,.codes=MAP_FAILED};
}
static int sr_import_begin(ScRangeImport*p,const char*output,uint64_t n){
    const char*raw=getenv("FISSIONDB_RANGE_RAW_BUILD");
    if((raw&&strcmp(raw,"0"))||!n||n>SC_RANGE_IMPORT_BYTES/2||n>SIZE_MAX/2)return 0;
    char*name=NULL;p->bytes=(size_t)n*2;
    p->dict=malloc((size_t)SC_RANGE_IMPORT_KEYS*sizeof(*p->dict));
    p->table=calloc(SC_RANGE_IMPORT_SLOTS,sizeof(*p->table));
    if(!p->dict||!p->table||asprintf(&name,"%s.codes.XXXXXX",output)<0)goto fallback;
    p->fd=mkstemp(name);if(p->fd<0)goto fallback;
    if(unlink(name))goto fallback;free(name);name=NULL;
    /* Reserve blocks before shared writes, so ordinary ENOSPC is a clean
     * optional-path failure rather than a SIGBUS during mmap population. */
    if(posix_fallocate(p->fd,0,(off_t)p->bytes))goto fallback;
    p->codes=mmap(NULL,p->bytes,PROT_READ|PROT_WRITE,MAP_SHARED,p->fd,0);
    if(p->codes==MAP_FAILED)goto fallback;
    madvise(p->codes,p->bytes,MADV_SEQUENTIAL);return 1;
fallback:
    if(name){if(p->fd>=0)unlink(name);free(name);}sr_import_clear(p);return 0;
}
static int sr_import_ordinal(ScRangeImport*p,uint64_t key,uint16_t*out){
    uint64_t h=key;h^=h>>33;h*=UINT64_C(0xff51afd7ed558ccd);
    h^=h>>33;h*=UINT64_C(0xc4ceb9fe1a85ec53);h^=h>>33;
    uint32_t slot=(uint32_t)h&(SC_RANGE_IMPORT_SLOTS-1);
    for(;;){
        uint32_t entry=p->table[slot];
        if(!entry){
            if(p->count==SC_RANGE_IMPORT_KEYS)return 1;
            uint32_t ordinal=p->count++;p->dict[ordinal]=key;p->table[slot]=ordinal+1;
            *out=(uint16_t)ordinal;return 0;
        }
        if(p->dict[entry-1]==key){*out=(uint16_t)(entry-1);return 0;}
        slot=(slot+1)&(SC_RANGE_IMPORT_SLOTS-1);
    }
}
int sc_range_build(void*index,const char*input,const char*validity,const char*output,uint32_t kind){
    RcIndex*x=index;
    if(!x||x->m.magic!=SC_MAGIC||!input||!output||kind<1||kind>3||!sr_little_endian()||
       x->m.N>SIZE_MAX/8||x->m.N>INT64_MAX/8||x->m.K>SIZE_MAX/sizeof(ScRangeCell))return -1;
    struct stat destination;
    if(!lstat(output,&destination)){errno=EEXIST;return -1;}if(errno!=ENOENT)return -1;
    int in=-1,vfd=-1,out=-1,rc=-1,parentfd=-1;char*tmp=NULL,*parent=NULL;
    const uint8_t*source=MAP_FAILED,*valid=MAP_FAILED;
    size_t source_bytes=0,valid_bytes=0;uint8_t*records=NULL,*payload=NULL;ScRangeCell*dirs=NULL;
    ScRangeImport imported={.fd=-1,.codes=MAP_FAILED};
    struct stat before,vbefore,after,ps,ss,psafter,ssafter;
    ScRangeHeader h={.magic=SC_RANGE_MAGIC,.version=1,.fingerprint=scc_fingerprint(x),
        .N=x->m.N,.K=x->m.K,.kind=kind};
    long page_size=sysconf(_SC_PAGESIZE);if(page_size<=0)goto done;
    uint64_t interval=UINT64_C(128)*1024*1024/((uint64_t)page_size*(validity?2u:1u));
    if(!interval)interval=1;if(interval>16384)interval=16384;uint32_t touched=0;
    in=open(input,O_RDONLY|O_CLOEXEC);
    if(in<0||fstat(in,&before)||(uint64_t)before.st_size!=h.N*8||
       fstat(x->prefix,&ps)||fstat(x->suffix,&ss)||
       (uint64_t)ps.st_size!=x->m.prefix_bytes||(uint64_t)ss.st_size!=x->m.suffix_bytes)goto done;
    source_bytes=(size_t)before.st_size;
    if(source_bytes){source=mmap(NULL,source_bytes,PROT_READ,MAP_PRIVATE,in,0);if(source==MAP_FAILED)goto done;madvise((void*)source,source_bytes,MADV_SEQUENTIAL);}
    if(validity){
        vfd=open(validity,O_RDONLY|O_CLOEXEC);
        if(vfd<0||fstat(vfd,&vbefore)||(uint64_t)vbefore.st_size!=h.N)goto done;
        valid_bytes=(size_t)vbefore.st_size;
        if(valid_bytes){valid=mmap(NULL,valid_bytes,PROT_READ,MAP_PRIVATE,vfd,0);if(valid==MAP_FAILED)goto done;madvise((void*)valid,valid_bytes,MADV_SEQUENTIAL);}
    }
    sr_import_begin(&imported,output,h.N);
    /* Validate even rows that have no stored assignment. A missing row may
     * contain any raw bits; its sidecar value is always canonical zero. */
    for(uint64_t i=0;i<h.N;i++){
        uint8_t present=validity?valid[i]:1;uint64_t key=0;
        if(present>1||(present&&sr_key(kind,pg_u64(source+i*8),&key)))goto done;
        if(imported.codes!=MAP_FAILED){
            uint16_t ordinal=UINT16_MAX;
            if(present&&sr_import_ordinal(&imported,key,&ordinal))sr_import_clear(&imported);
            else imported.codes[i]=ordinal;
        }
        if(++touched>=interval){if(sr_release_input(source,source_bytes,valid,valid_bytes))goto done;touched=0;}
    }
    if(sr_release_input(source,source_bytes,valid,valid_bytes))goto done;touched=0;
    if(imported.codes!=MAP_FAILED){
        if(msync(imported.codes,imported.bytes,MS_SYNC)||fsync(imported.fd)||
           mprotect(imported.codes,imported.bytes,PROT_READ))goto done;
        free(imported.table);imported.table=NULL;
        if(source!=MAP_FAILED){munmap((void*)source,source_bytes);source=MAP_FAILED;}
        if(valid!=MAP_FAILED){munmap((void*)valid,valid_bytes);valid=MAP_FAILED;}
        /* Sequential input files no longer compete with the bounded ordinal
         * table during the random document-to-cell gather. Keep FDs for the
         * final source-immutability checks. Do not purge ordinal mappings. */
        posix_fadvise(in,0,0,POSIX_FADV_DONTNEED);
        if(vfd>=0)posix_fadvise(vfd,0,0,POSIX_FADV_DONTNEED);
        madvise(imported.codes,imported.bytes,MADV_RANDOM);
    }else{
        if(source_bytes)madvise((void*)source,source_bytes,MADV_RANDOM);
        if(valid_bytes)madvise((void*)valid,valid_bytes,MADV_RANDOM);
    }
    dirs=calloc((size_t)h.K,sizeof(*dirs));uint32_t maximum=0;
    for(uint32_t k=0;k<h.K;k++)if(x->cells[k].count>maximum)maximum=x->cells[k].count;
    uint64_t record_bytes=rc_align((uint64_t)(maximum?maximum:1)*sizeof(RcSecondary));
    uint64_t payload_bytes=sr_payload_bytes(maximum);
    if(!dirs||record_bytes>SIZE_MAX||payload_bytes>SIZE_MAX||payload_bytes>UINT32_MAX||
       posix_memalign((void**)&records,4096,(size_t)record_bytes))goto done;
    payload=malloc((size_t)(payload_bytes?payload_bytes:1));
    if(!payload||asprintf(&tmp,"%s.tmp.XXXXXX",output)<0)goto done;
    parent=strdup(output);if(!parent)goto done;char*slash=strrchr(parent,'/');
    if(slash){if(slash==parent)slash[1]=0;else *slash=0;}else strcpy(parent,".");
    parentfd=open(parent,O_RDONLY|O_DIRECTORY|O_CLOEXEC);if(parentfd<0)goto done;
    out=mkstemp(tmp);if(out<0)goto done;
    uint64_t end=sizeof(h)+h.K*sizeof(*dirs);
    for(uint32_t k=0;k<h.K;k++){
        const RcCell*cell=x->cells+k;uint32_t n=cell->count;
        uint64_t bytes=rc_align((uint64_t)n*sizeof(RcSecondary)),size=sr_payload_bytes(n),bitmap=sr_bitmap_bytes(n);
        if(end>INT64_MAX||size>(uint64_t)INT64_MAX-end)goto done;
        if(n&&pg_read(x->suffix,records,(size_t)bytes,cell->suffix))goto done;
        for(uint64_t off=0;off<bytes;off+=4096)
            if(XXH64(records+off,4096,(cell->suffix+off)/4096)!=x->checksums[(cell->suffix+off)/4096])goto done;
        memset(payload,0,(size_t)size);uint64_t lo=UINT64_MAX,hi=0;uint32_t present_count=0;
        for(uint32_t j=0;j<n;j++){
            const RcSecondary*r=(const RcSecondary*)records+j;
            if(r->id>=h.N||r->offset!=8+(uint64_t)r->id*x->m.input*2)goto done;
            uint8_t present;uint64_t key=0;
            if(imported.codes!=MAP_FAILED){
                uint16_t ordinal=imported.codes[r->id];present=ordinal!=UINT16_MAX;
                if(present){if(ordinal>=imported.count)goto done;key=imported.dict[ordinal];}
            }else{
                present=validity?valid[r->id]:1;
                if(present>1||(present&&sr_key(kind,pg_u64(source+(uint64_t)r->id*8),&key)))goto done;
            }
            if(present){
                payload[j>>3]|=(uint8_t)(1u<<(j&7));memcpy(payload+bitmap+(uint64_t)j*8,&key,8);
                if(key<lo)lo=key;if(key>hi)hi=key;present_count++;
            }
            if(imported.codes==MAP_FAILED&&++touched>=interval){if(sr_release_input(source,source_bytes,valid,valid_bytes))goto done;touched=0;}
        }
        dirs[k]=(ScRangeCell){end,lo,hi,XXH64(payload,(size_t)size,k),n,present_count,(uint32_t)size,0};
        if(pg_write(out,payload,(size_t)size,end))goto done;end+=size;
    }
    h.bytes=end;h.checksum=sr_checksum(h,dirs);
    if(pg_write(out,&h,sizeof(h),0)||pg_write(out,dirs,(size_t)h.K*sizeof(*dirs),sizeof(h))||
       ftruncate(out,(off_t)end)||fsync(out)||fstat(in,&after)||!sc_same_stat(&before,&after)||
       (validity&&(fstat(vfd,&after)||!sc_same_stat(&vbefore,&after)))||
       fstat(x->prefix,&psafter)||!sc_same_stat(&ps,&psafter)||
       fstat(x->suffix,&ssafter)||!sc_same_stat(&ss,&ssafter))goto done;
    /* Exclusive publication never replaces an existing column. */
    if(link(tmp,output)||fsync(parentfd))goto done;rc=0;
done:
    sr_import_clear(&imported);
    if(source!=MAP_FAILED)munmap((void*)source,source_bytes);
    if(valid!=MAP_FAILED)munmap((void*)valid,valid_bytes);
    if(in>=0)close(in);if(vfd>=0)close(vfd);if(out>=0)close(out);if(parentfd>=0)close(parentfd);
    if(tmp){unlink(tmp);free(tmp);}free(parent);free(dirs);free(records);free(payload);return rc;
}

static int sr_compile(const ScRangePredicate*q,ScRangeCompiled*c,RcIndex*x){
    ScRange*column=q->column;uint32_t f=q->flags;
    if(!column||column->owner!=sc_owner(x)||column->h.magic!=SC_RANGE_MAGIC||q->reserved||
       (f&~15u)||((f&SC_RANGE_LO_INC)&&!(f&SC_RANGE_LO))||
       ((f&SC_RANGE_HI_INC)&&!(f&SC_RANGE_HI)))return -1;
    *c=(ScRangeCompiled){.column=column,.flags=f};
    if((f&SC_RANGE_LO)&&sr_key(column->h.kind,q->lower,&c->lower))return -1;
    if((f&SC_RANGE_HI)&&sr_key(column->h.kind,q->upper,&c->upper))return -1;
    if((f&3)==3&&(c->lower>c->upper||(c->lower==c->upper&&(f&12)!=12)))c->empty=1;
    return 0;
}
static int sr_match(const ScRangeCompiled*c,uint64_t key){
    if(c->empty)return 0;
    return (!(c->flags&SC_RANGE_LO)||key>c->lower||(key==c->lower&&(c->flags&SC_RANGE_LO_INC)))&&
           (!(c->flags&SC_RANGE_HI)||key<c->upper||(key==c->upper&&(c->flags&SC_RANGE_HI_INC)));
}
static int sr_cell_may_match(const ScRangeCompiled*c,const ScRangeCell*d){
    if(c->empty||!d->present)return 0;
    if((c->flags&SC_RANGE_LO)&&(d->hi<c->lower||(d->hi==c->lower&&!(c->flags&SC_RANGE_LO_INC))))return 0;
    if((c->flags&SC_RANGE_HI)&&(d->lo>c->upper||(d->lo==c->upper&&!(c->flags&SC_RANGE_HI_INC))))return 0;
    return 1;
}
static int sr_plan_begin(ScCatPlan*p){
    ScRangePlan*r=p->range_plan;if(!r)return 0;
    if(r->count>8||p->n>8-r->count||(r->count&&!r->predicates)||!p->eligible||!p->stats)return -1;
    double begin=now_ms();SCC_PROFILE_BEGIN(profile_plan);
    p->initial_scratch+=sizeof(*r);p->stats->scratch_bytes=p->initial_scratch;
    for(uint32_t f=0;f<r->count;f++){
        ScRangeCompiled*c=r->compiled+f;if(sr_compile(r->predicates+f,c,p->x))return -1;
        p->stats->directory_bytes+=sr_resident(c->column);
        for(uint32_t k=0;k<p->x->m.K;k++)p->eligible[k]&=(uint8_t)sr_cell_may_match(c,c->column->cells+k);
    }
    uint64_t eligible=0;for(uint32_t k=0;k<p->x->m.K;k++)eligible+=p->eligible[k];
    p->stats->eligible_cells=eligible;p->stats->metadata_ns+=(uint64_t)((now_ms()-begin)*1e6);
    SCC_PROFILE_END(0,profile_plan);return 0;
}

/* Verify every stored key, including keys already excluded by another field.
 * Directory extrema and presence counts are checked against the payload, so
 * semantically malformed data is rejected even with a recomputed checksum. */
static int sr_apply_mask(const ScRangeCompiled*c,uint32_t cell,const uint8_t*data,uint8_t*mask){
    const ScRangeCell*d=c->column->cells+cell;
    uint64_t bitmap=sr_bitmap_bytes(d->count),used=((uint64_t)d->count+7)/8,lo=UINT64_MAX,hi=0;
    if((d->count&7)&&(data[used-1]>>(d->count&7)))return -1;
    for(uint64_t i=used;i<bitmap;i++)if(data[i])return -1;
    uint32_t present_count=0;
    for(uint32_t j=0;j<d->count;j++){
        uint64_t key=pg_u64(data+bitmap+(uint64_t)j*8);uint8_t present=(data[j>>3]>>(j&7))&1;
        if(present){
            if(!sr_valid_key(c->column->h.kind,key))return -1;
            if(key<lo)lo=key;if(key>hi)hi=key;present_count++;
            mask[j]&=(uint8_t)sr_match(c,key);
        }else{if(key)return -1;mask[j]=0;}
    }
    return present_count==d->present&&lo==d->lo&&hi==d->hi?0:-1;
}
static int sr_ring_abort(ScCatPlan*p){
    if(p->ring_ready){io_uring_queue_exit(&p->ring);p->ring_ready=0;}return -1;
}
static int sr_batch_masks(ScCatPlan*p,const PgCandidate*routes,const RcBatch*b,
                          const uint32_t mask_offsets[RC_WIDTH]){
    ScRangePlan*r=p->range_plan;if(!r||!r->count||!b->count)return 0;
    if(b->count>RC_WIDTH)return -1;
    double begin=now_ms();
    if(!p->ring_ready){if(io_uring_queue_init(RC_WIDTH,&p->ring,0))return -1;p->ring_ready=1;}
    for(uint32_t f=0;f<r->count;f++){
        const ScRangeCompiled*c=r->compiled+f;ScRange*column=c->column;
        size_t offsets[RC_WIDTH],inner[RC_WIDTH],lengths[RC_WIDTH],expected[RC_WIDTH],bytes=0;
        uint64_t file_offsets[RC_WIDTH];int direct=column->direct_fd>=0;
        for(uint32_t i=0;i<b->count;i++){
            uint32_t k=routes[b->route[i]].id;const ScRangeCell*d=column->cells+k;
            if((uint64_t)mask_offsets[i]+d->count>p->mask_capacity)return -1;
            offsets[i]=bytes;file_offsets[i]=direct?d->offset&~UINT64_C(4095):d->offset;
            inner[i]=d->offset-file_offsets[i];lengths[i]=direct?rc_align(inner[i]+d->bytes):d->bytes;
            expected[i]=lengths[i];
            if(file_offsets[i]>column->h.bytes)return -1;
            if(expected[i]>column->h.bytes-file_offsets[i])expected[i]=column->h.bytes-file_offsets[i];
            if(lengths[i]>SIZE_MAX-bytes)return -1;bytes+=lengths[i];
        }
        if(bytes>p->payload_capacity){
            uint8_t*m=NULL;if(posix_memalign((void**)&m,4096,bytes?bytes:4096))return -1;
            free(p->payload);p->payload=m;p->payload_capacity=bytes;
        }
        p->stats->scratch_bytes=p->initial_scratch+p->mask_capacity+p->payload_capacity+p->lookup_capacity;
        SCC_PROFILE_BEGIN(profile_io);
        if(io_uring_sq_space_left(&p->ring)<b->count)return sr_ring_abort(p);
        for(uint32_t i=0;i<b->count;i++){
            struct io_uring_sqe*sqe=io_uring_get_sqe(&p->ring);if(!sqe)return sr_ring_abort(p);
            io_uring_prep_read(sqe,direct?column->direct_fd:column->fd,p->payload+offsets[i],lengths[i],file_offsets[i]);
            io_uring_sqe_set_data64(sqe,i);
        }
        uint32_t submitted=0;while(submitted<b->count){
            int n=io_uring_submit(&p->ring);if(n==-EINTR)continue;if(n<=0)return sr_ring_abort(p);submitted+=(uint32_t)n;
        }
        int failed=0;for(uint32_t i=0;i<b->count;i++){
            struct io_uring_cqe*cqe=NULL;int n;do{n=io_uring_wait_cqe(&p->ring,&cqe);}while(n==-EINTR);
            if(n||!cqe)return sr_ring_abort(p);
            uint64_t slot=io_uring_cqe_get_data64(cqe);
            if(slot>=b->count||cqe->res<0||(size_t)cqe->res!=expected[slot])failed=1;
            io_uring_cqe_seen(&p->ring,cqe);
        }
        p->stats->metadata_reads+=b->count;p->stats->metadata_bytes+=bytes;if(failed)return -1;
        SCC_PROFILE_END(1,profile_io);
        for(uint32_t i=0;i<b->count;i++){
            uint32_t k=routes[b->route[i]].id;const ScRangeCell*d=column->cells+k;
            const uint8_t*data=p->payload+offsets[i]+inner[i];SCC_PROFILE_BEGIN(profile_check);
            if(XXH64(data,d->bytes,k)!=d->checksum)return -1;
            SCC_PROFILE_END(2,profile_check);SCC_PROFILE_BEGIN(profile_decode);
            if(sr_apply_mask(c,k,data,p->mask+mask_offsets[i]))return -1;
            SCC_PROFILE_END(3,profile_decode);
        }
    }
    p->stats->metadata_ns+=(uint64_t)((now_ms()-begin)*1e6);return 0;
}
