#ifndef FISSION_RESIDUAL_REPACK_INCLUDED
#define FISSION_RESIDUAL_REPACK_INCLUDED
/* Offline, immutable locality experiment. Include after rc_* helpers.
 * Reorders paired prefix/secondary records within each cell, never across cells.
 * Every record byte, count, extent offset, anchor and quantization coefficient is
 * preserved. Only record order and checksums change. No full vectors are read.
 * Prefix-score ties can be visited in a different order by score-only heaps.
 */
typedef struct {int32_t projection;uint32_t original;} RcRepackOrder;
static int rc_repack_order_cmp(const void*a,const void*b){
    const RcRepackOrder*x=a,*y=b;
    if(x->projection!=y->projection)return x->projection>y->projection?-1:1;
    return (x->original>y->original)-(x->original<y->original);
}
static uint32_t rc_repack_hamming(const RcPrefix*a,const RcPrefix*b){
    uint32_t distance=0;
    for(uint32_t i=0;i<RC_PREFIX_CODE;i+=8){uint64_t x,y;memcpy(&x,a->code+i,8);memcpy(&y,b->code+i,8);distance+=(uint32_t)__builtin_popcountll(x^y);}
    return distance;
}
static int rc_repack_partition(const RcPrefix*prefix,uint32_t*order,uint32_t n,uint32_t tile,uint64_t seed){
    if(n<=tile)return 0;
    uint32_t ia=0,ib=1,furthest=0;uint64_t rng=mix(seed^((uint64_t)n<<32)^order[0]);
    for(uint32_t attempt=0;attempt<16;attempt++){
        uint32_t a=(uint32_t)((rng=mix(rng))%n),b=(uint32_t)((rng=mix(rng))%n);
        uint32_t distance=rc_repack_hamming(prefix+order[a],prefix+order[b]);
        if(distance>furthest){furthest=distance;ia=a;ib=b;}
    }
    RcRepackOrder*rank=malloc((size_t)n*sizeof(*rank));if(!rank)return -1;
    const RcPrefix*a=prefix+order[ia],*b=prefix+order[ib];
    for(uint32_t i=0;i<n;i++)rank[i]=(RcRepackOrder){
        (int32_t)rc_repack_hamming(prefix+order[i],b)-(int32_t)rc_repack_hamming(prefix+order[i],a),order[i]};
    qsort(rank,n,sizeof(*rank),rc_repack_order_cmp);
    for(uint32_t i=0;i<n;i++)order[i]=rank[i].original;
    free(rank);
    if(rc_repack_partition(prefix,order,n/2,tile,mix(seed+1)))return -1;
    return rc_repack_partition(prefix,order+n/2,n-n/2,tile,mix(seed+2));
}
static int rc_repack_unchanged(const struct stat*a,const struct stat*b){
    return a->st_dev==b->st_dev&&a->st_ino==b->st_ino&&a->st_size==b->st_size&&
        a->st_mtim.tv_sec==b->st_mtim.tv_sec&&a->st_mtim.tv_nsec==b->st_mtim.tv_nsec;
}

/* Caller creates a fresh output directory. Partial files are retained on error
 * for diagnosis; output files use O_EXCL and input descriptors use O_RDONLY. */
int rc_repack(const char*input,const char*output,uint32_t tile){
    if(!input||!output||!tile||tile>65536)return -1;
    int mf=-1,pf=-1,sf=-1,om=-1,op=-1,os=-1,result=-2;
    uint8_t*meta=NULL,*raw_prefix=NULL,*raw_secondary=NULL,*new_prefix=NULL,*new_secondary=NULL;
    uint32_t*order=NULL;struct stat ms,ps,ss,after;char path[4096];
    snprintf(path,sizeof(path),"%s/meta.bin",input);mf=open(path,O_RDONLY);
    if(mf<0||fstat(mf,&ms)||ms.st_size<(off_t)(sizeof(RcMeta)+8))goto done;
    meta=malloc((size_t)ms.st_size);if(!meta||pg_read(mf,meta,(size_t)ms.st_size,0))goto done;
    RcMeta*m=(RcMeta*)meta;
    if(m->magic!=RC_MAGIC||!(m->version==RC_BITS||(RC_BITS==128&&m->version==1))||m->D!=1024||
       !m->K||m->K>UINT32_MAX||!m->input||m->input>1024||m->prefix_bytes%4096||m->suffix_bytes%4096||
       m->suffix_bytes/4096>SIZE_MAX/8||
       (uint64_t)ms.st_size!=sizeof(*m)+m->K*(sizeof(RcCell)+m->input+4)+m->suffix_bytes/4096*8+8||
       XXH64(meta,(size_t)ms.st_size-8,0)!=pg_u64(meta+ms.st_size-8)){result=-3;goto done;}
    RcCell*cells=(RcCell*)(meta+sizeof(*m));
    uint8_t*hashes=meta+sizeof(*m)+m->K*(sizeof(RcCell)+m->input+4);
    uint64_t next_prefix=0,next_secondary=0;uint32_t largest=0;
    for(uint32_t k=0;k<m->K;k++){
        RcCell*c=cells+k;uint64_t pn=rc_align((uint64_t)c->count*sizeof(RcPrefix)),sn=rc_align((uint64_t)c->count*sizeof(RcSecondary));
        if(c->count>RC_BUFFER/sizeof(RcPrefix)||c->prefix!=next_prefix||c->suffix!=next_secondary||
           c->prefix>m->prefix_bytes||pn>m->prefix_bytes-c->prefix||
           c->suffix>m->suffix_bytes||sn>m->suffix_bytes-c->suffix){result=-4;goto done;}
        next_prefix+=pn;next_secondary+=sn;if(c->count>largest)largest=c->count;
    }
    if(next_prefix!=m->prefix_bytes||next_secondary!=m->suffix_bytes){result=-4;goto done;}
    snprintf(path,sizeof(path),"%s/prefix.bin",input);pf=open(path,O_RDONLY);
    snprintf(path,sizeof(path),"%s/suffix.bin",input);sf=open(path,O_RDONLY);
    if(pf<0||sf<0||fstat(pf,&ps)||fstat(sf,&ss)||(uint64_t)ps.st_size!=m->prefix_bytes||(uint64_t)ss.st_size!=m->suffix_bytes)goto done;
    size_t prefix_capacity=(size_t)rc_align((uint64_t)largest*sizeof(RcPrefix));
    size_t secondary_capacity=(size_t)rc_align((uint64_t)largest*sizeof(RcSecondary));
    raw_prefix=malloc(prefix_capacity?prefix_capacity:1);new_prefix=malloc(prefix_capacity?prefix_capacity:1);
    raw_secondary=malloc(secondary_capacity?secondary_capacity:1);new_secondary=malloc(secondary_capacity?secondary_capacity:1);
    order=malloc(largest?(size_t)largest*sizeof(*order):1);
    if(!raw_prefix||!new_prefix||!raw_secondary||!new_secondary||!order){result=-5;goto done;}
    snprintf(path,sizeof(path),"%s/prefix.bin",output);op=open(path,O_WRONLY|O_CREAT|O_EXCL,0600);
    snprintf(path,sizeof(path),"%s/suffix.bin",output);os=open(path,O_WRONLY|O_CREAT|O_EXCL,0600);
    if(op<0||os<0)goto done;
    for(uint32_t k=0;k<m->K;k++){
        RcCell*c=cells+k;uint32_t n=c->count;
        size_t pn=(size_t)rc_align((uint64_t)n*sizeof(RcPrefix)),sn=(size_t)rc_align((uint64_t)n*sizeof(RcSecondary));
        if(!n)continue;
        if(pg_read(pf,raw_prefix,pn,c->prefix)||pg_read(sf,raw_secondary,sn,c->suffix)){result=-6;goto done;}
        if(XXH64(raw_prefix,(size_t)n*sizeof(RcPrefix),k)!=c->checksum){result=-7;goto done;}
        for(size_t j=0;j<sn;j+=4096){uint64_t page=(c->suffix+j)/4096;
            if(XXH64(raw_secondary+j,4096,page)!=pg_u64(hashes+page*8)){result=-8;goto done;}}
        for(uint32_t i=0;i<n;i++)order[i]=i;
        if(rc_repack_partition((const RcPrefix*)raw_prefix,order,n,tile,mix(m->seed^((uint64_t)k<<32)))){result=-9;goto done;}
        memset(new_prefix,0,pn);memset(new_secondary,0,sn);
        for(uint32_t i=0;i<n;i++){
            memcpy(new_prefix+(size_t)i*sizeof(RcPrefix),raw_prefix+(size_t)order[i]*sizeof(RcPrefix),sizeof(RcPrefix));
            memcpy(new_secondary+(size_t)i*sizeof(RcSecondary),raw_secondary+(size_t)order[i]*sizeof(RcSecondary),sizeof(RcSecondary));
        }
        c->checksum=XXH64(new_prefix,(size_t)n*sizeof(RcPrefix),k);
        for(size_t j=0;j<sn;j+=4096){uint64_t page=(c->suffix+j)/4096,value=XXH64(new_secondary+j,4096,page);memcpy(hashes+page*8,&value,8);}
        if(pg_write(op,new_prefix,pn,c->prefix)||pg_write(os,new_secondary,sn,c->suffix)){result=-10;goto done;}
    }
    if(fstat(mf,&after)||!rc_repack_unchanged(&ms,&after)||fstat(pf,&after)||!rc_repack_unchanged(&ps,&after)||
       fstat(sf,&after)||!rc_repack_unchanged(&ss,&after)){result=-11;goto done;}
    if(fsync(op)||fsync(os)){result=-12;goto done;}
    uint64_t hash=XXH64(meta,(size_t)ms.st_size-8,0);memcpy(meta+ms.st_size-8,&hash,8);
    snprintf(path,sizeof(path),"%s/meta.bin",output);om=open(path,O_WRONLY|O_CREAT|O_EXCL,0600);
    if(om<0||pg_write(om,meta,(size_t)ms.st_size,0)||fsync(om)){result=-13;goto done;}
    result=0;
done:
    if(mf>=0)close(mf);if(pf>=0)close(pf);if(sf>=0)close(sf);
    if(om>=0)close(om);if(op>=0)close(op);if(os>=0)close(os);
    free(meta);free(raw_prefix);free(raw_secondary);free(new_prefix);free(new_secondary);free(order);
    return result;
}

#endif
