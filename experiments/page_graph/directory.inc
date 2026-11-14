/* Research-only two-stage disk directory for immutable format-4 page graphs.
 * Include after page_graph.c's definitions. The source pages, records and graph
 * are untouched. Directory entries are copied from existing inline links, not
 * decoded or requantized, so this experiment changes navigation only.
 *
 * API: build(out); open(out, journal); close(handle); query(handle, query,
 *      cell_probes, page_budget, rerank, ids10, scores10, PgStats*).
 * Optional truth/diagnostic wrappers have the same semantics as pg_set_truth.
 * Stats bytes include directory and data-page reads; pages counts data pages;
 * neighbors counts directory descriptors; rounds counts pre-rerank IO batches.
 */
#define PG_DIRECTORY_MAGIC UINT64_C(0x3152494447505346)
#define PG_DIRECTORY_BLOCK 4096u
#define PG_DIRECTORY_CAP ((PG_DIRECTORY_BLOCK-32u)/sizeof(PgEdge))
typedef struct {
    uint32_t cell,count,reserved[2];
    uint64_t checksum,first_page;
} PgDirectoryHead;
typedef struct {
    uint64_t magic,version,K,P,blocks,source_meta_hash,source_size,source_mtime_ns;
} PgDirectoryMeta;
typedef struct {
    PgIndex*x;int fd;PgDirectoryMeta meta;uint64_t*offsets;uint64_t owned;
} PgDirectory;
_Static_assert(sizeof(PgDirectoryHead)==32&&sizeof(PgDirectoryMeta)==64,"directory layout");
_Static_assert(PG_DIRECTORY_CAP==53,"format-4 descriptor width");

static uint64_t pg_directory_mtime(const struct stat*s){
    return (uint64_t)s->st_mtim.tv_sec*UINT64_C(1000000000)+(uint64_t)s->st_mtim.tv_nsec;
}
static int pg_directory_source_meta(const char*out,PgMeta*m,uint32_t**ranges,uint64_t*hash){
    char path[4096];snprintf(path,sizeof(path),"%s/meta.bin",out);int fd=open(path,O_RDONLY);
    struct stat st;uint8_t*bytes=NULL;int rc=-1;if(fd<0)return -1;
    if(fstat(fd,&st)||st.st_size<(off_t)sizeof(*m)||pg_read(fd,m,sizeof(*m),0))goto done;
    if(m->magic!=PG_MAGIC||m->version!=4||m->D!=1024||m->input<1||m->input>1024||
       !m->K||m->K>=UINT32_MAX||!m->P||m->P>=UINT32_MAX)goto done;
    uint64_t size=sizeof(*m)+m->K*m->D+m->K*4+(m->K+1)*4;
    if((uint64_t)st.st_size!=size||size>SIZE_MAX)goto done;
    bytes=malloc((size_t)size);if(!bytes||pg_read(fd,bytes,(size_t)size,0))goto done;
    *hash=XXH64(bytes,(size_t)size,0);
    if(ranges){
        uint32_t*r=malloc((size_t)(m->K+1)*4);if(!r)goto done;
        memcpy(r,bytes+sizeof(*m)+m->K*m->D+m->K*4,(size_t)(m->K+1)*4);
        if(r[0]!=0||r[m->K]!=m->P){free(r);goto done;}
        for(uint32_t k=0;k<m->K;k++)if(r[k]>r[k+1]){free(r);goto done;}
        *ranges=r;
    }
    rc=0;
done:free(bytes);close(fd);return rc;
}

int pg_directory_build(const char*out){
    if(!out)return -1;
    PgMeta m;uint32_t*ranges=NULL;uint64_t source_hash=0;
    if(pg_directory_source_meta(out,&m,&ranges,&source_hash))return -2;
    char source[4096],data_path[4096],meta_path[4096];
    snprintf(source,sizeof(source),"%s/pages.bin",out);
    snprintf(data_path,sizeof(data_path),"%s/directory.bin",out);
    snprintf(meta_path,sizeof(meta_path),"%s/directory.meta",out);
    int src=-1,dst=-1,mfd=-1,rc=-3,created_data=0,created_meta=0;
    PgEdge*descs=NULL;uint8_t*present=NULL,*metadata=NULL;uint64_t*offsets=NULL;
    struct stat before,after;src=open(source,O_RDONLY);
    if(src<0||fstat(src,&before)||(uint64_t)before.st_size!=m.P*PG_SIZE)goto done;
    dst=open(data_path,O_WRONLY|O_CREAT|O_EXCL,0600);if(dst<0)goto done;created_data=1;
    descs=malloc((size_t)m.P*sizeof(*descs));present=calloc((size_t)m.P,1);
    offsets=calloc((size_t)m.K+1,sizeof(*offsets));if(!descs||!present||!offsets){rc=-4;goto done;}
    uint8_t page[PG_SIZE];uint64_t unique=0;
    for(uint32_t p=0;p<m.P;p++){
        if(pg_read(src,page,sizeof(page),(uint64_t)p*PG_SIZE)){rc=-5;goto done;}
        PgHead*h=(PgHead*)page;uint64_t crc=h->checksum;h->checksum=0;
        if(crc!=XXH64(page,sizeof(page),0)||h->cell>=m.K||h->count>PG_CAP||h->degree>PG_EDGES||
           p<ranges[h->cell]||p>=ranges[h->cell+1]){rc=-6;goto done;}
        PgEdge*edges=(PgEdge*)(page+sizeof(PgHead)+PG_CAP*84);
        for(uint32_t i=0;i<h->degree;i++){
            PgEdge*e=edges+i;
            if(e->page>=m.P||e->cell>=m.K||e->page<ranges[e->cell]||e->page>=ranges[e->cell+1]||
               !isfinite(h2f(e->beta))||!isfinite(h2f(e->gain))){rc=-7;goto done;}
            if(present[e->page]){if(memcmp(descs+e->page,e,sizeof(*e))){rc=-8;goto done;}}
            else{descs[e->page]=*e;present[e->page]=1;unique++;}
        }
    }
    /* p-1/p+1 links cover every descriptor for this multi-page prototype. */
    if(unique!=m.P){rc=-9;goto done;}
    for(uint32_t k=0;k<m.K;k++)offsets[k+1]=offsets[k]+((uint64_t)ranges[k+1]-ranges[k]+PG_DIRECTORY_CAP-1)/PG_DIRECTORY_CAP;
    uint8_t block[PG_DIRECTORY_BLOCK];
    for(uint32_t k=0;k<m.K;k++){
        uint32_t p=ranges[k];
        for(uint64_t b=offsets[k];b<offsets[k+1];b++){
            memset(block,0,sizeof(block));PgDirectoryHead*h=(PgDirectoryHead*)block;
            h->cell=k;h->first_page=p;h->count=ranges[k+1]-p;if(h->count>PG_DIRECTORY_CAP)h->count=PG_DIRECTORY_CAP;
            memcpy(block+sizeof(*h),descs+p,(size_t)h->count*sizeof(PgEdge));p+=h->count;
            h->checksum=XXH64(block,sizeof(block),0);
            if(pg_write(dst,block,sizeof(block),b*PG_DIRECTORY_BLOCK)){rc=-10;goto done;}
        }
    }
    if(fstat(src,&after)||before.st_size!=after.st_size||pg_directory_mtime(&before)!=pg_directory_mtime(&after)||fsync(dst)){rc=-11;goto done;}
    PgDirectoryMeta dm={PG_DIRECTORY_MAGIC,1,m.K,m.P,offsets[m.K],source_hash,(uint64_t)before.st_size,pg_directory_mtime(&before)};
    size_t meta_size=sizeof(dm)+(size_t)(m.K+1)*sizeof(*offsets)+8;
    metadata=malloc(meta_size);if(!metadata){rc=-12;goto done;}
    memcpy(metadata,&dm,sizeof(dm));memcpy(metadata+sizeof(dm),offsets,(size_t)(m.K+1)*8);
    uint64_t crc=XXH64(metadata,meta_size-8,0);memcpy(metadata+meta_size-8,&crc,8);
    mfd=open(meta_path,O_WRONLY|O_CREAT|O_EXCL,0600);if(mfd<0){rc=-13;goto done;}created_meta=1;
    if(pg_write(mfd,metadata,meta_size,0)||fsync(mfd)){rc=-14;goto done;}
    rc=0;
done:
    if(src>=0)close(src);if(dst>=0)close(dst);if(mfd>=0)close(mfd);
    if(rc){if(created_data)unlink(data_path);if(created_meta)unlink(meta_path);}
    free(ranges);free(descs);free(present);free(offsets);free(metadata);return rc;
}

void*pg_directory_open(const char*out,const char*log){
    if(!out||!log)return NULL;
    PgDirectory*d=calloc(1,sizeof(*d));if(!d)return NULL;d->fd=-1;
    PgMeta m;uint64_t hash=0;if(pg_directory_source_meta(out,&m,NULL,&hash)){free(d);return NULL;}
    char path[4096];snprintf(path,sizeof(path),"%s/directory.meta",out);int fd=open(path,O_RDONLY);
    struct stat st;uint8_t*metadata=NULL;
    if(fd<0)goto fail;
    size_t size=sizeof(PgDirectoryMeta)+(size_t)(m.K+1)*8+8;
    if(fstat(fd,&st)||(uint64_t)st.st_size!=size)goto fail;
    metadata=malloc(size);if(!metadata||pg_read(fd,metadata,size,0))goto fail;close(fd);fd=-1;
    if(XXH64(metadata,size-8,0)!=pg_u64(metadata+size-8))goto fail;
    memcpy(&d->meta,metadata,sizeof(d->meta));PgDirectoryMeta*dm=&d->meta;
    if(dm->magic!=PG_DIRECTORY_MAGIC||dm->version!=1||dm->K!=m.K||dm->P!=m.P||dm->source_meta_hash!=hash)goto fail;
    d->offsets=malloc((size_t)(m.K+1)*8);if(!d->offsets)goto fail;
    memcpy(d->offsets,metadata+sizeof(*dm),(size_t)(m.K+1)*8);free(metadata);metadata=NULL;
    if(d->offsets[0]!=0||d->offsets[m.K]!=dm->blocks||dm->blocks>UINT64_MAX/PG_DIRECTORY_BLOCK)goto fail;
    for(uint32_t k=0;k<m.K;k++)if(d->offsets[k]>d->offsets[k+1])goto fail;
    d->x=pg_open(out,log);if(!d->x)goto fail;
    if(fstat(d->x->fd,&st)||(uint64_t)st.st_size!=dm->source_size||pg_directory_mtime(&st)!=dm->source_mtime_ns)goto fail;
    for(uint32_t k=0;k<m.K;k++)if(d->offsets[k+1]-d->offsets[k]!=
       ((uint64_t)d->x->ranges[k+1]-d->x->ranges[k]+PG_DIRECTORY_CAP-1)/PG_DIRECTORY_CAP)goto fail;
    snprintf(path,sizeof(path),"%s/directory.bin",out);d->fd=open(path,O_RDONLY|O_DIRECT);
    if(d->fd<0||fstat(d->fd,&st)||(uint64_t)st.st_size!=dm->blocks*PG_DIRECTORY_BLOCK)goto fail;
    /* Two sorted read waves need no per-page visited set or graph frontier. */
    free(d->x->seen);free(d->x->position);free(d->x->frontier);
    d->x->seen=NULL;d->x->position=NULL;d->x->frontier=NULL;
    d->x->owned-=m.P*(8+sizeof(Hit));
    d->owned=d->x->owned+sizeof(*d)+(m.K+1)*8;return d;
fail:
    if(fd>=0)close(fd);if(d->fd>=0)close(d->fd);if(d->x)pg_close(d->x);
    free(d->offsets);free(metadata);free(d);return NULL;
}
void pg_directory_close(void*ptr){PgDirectory*d=ptr;if(!d)return;pg_close(d->x);close(d->fd);free(d->offsets);free(d);}
void pg_directory_set_truth(void*ptr,const uint32_t*ids10){if(ptr)pg_set_truth(((PgDirectory*)ptr)->x,ids10);}
void pg_directory_diagnostics(void*ptr,uint64_t out[5]){pg_diagnostics(ptr?((PgDirectory*)ptr)->x:NULL,out);}
static int pg_directory_id_cmp(const void*a,const void*b){
    uint32_t x=((const Hit*)a)->id,y=((const Hit*)b)->id;return (x>y)-(x<y);
}

int pg_directory_query(void*ptr,const float*q,uint32_t probes,uint32_t page_budget,uint32_t rr,
                       uint32_t*out,float*values,PgStats*st){
    PgDirectory*d=ptr;PgIndex*x=d?d->x:NULL;
    if(x)memset(x->diagnostics,0,sizeof(x->diagnostics));
    if(!x||!q||!out||!values||!st||!probes||probes>x->m.K||!page_budget||!rr||rr>UINT32_MAX/2)return -1;
    if(page_budget>x->m.P)page_budget=(uint32_t)x->m.P;
    memset(st,0,sizeof(*st));double began=now_ms();int rc=-2;
    float qn[1024]={0},qr[1024],norm=0,mx=0;int8_t q8[1024];
    for(uint32_t j=0;j<x->m.input;j++)norm+=q[j]*q[j];if(!(norm>0)||!isfinite(norm))return -2;
    for(uint32_t j=0;j<1024;j++){qn[j]=j<x->m.input?q[j]/sqrtf(norm):0;mx=fmaxf(mx,fabsf(qn[j]));}
    float qscale=mx/127;for(uint32_t j=0;j<1024;j++)q8[j]=lrintf(qn[j]*127/(mx+1e-9f));rot_seeded(qn,qr,x->signs,1024);
    Hit*seeds=malloc((size_t)probes*sizeof(*seeds)),*pages=malloc((size_t)page_budget*sizeof(*pages));
    PgCandidate*hits=malloc((size_t)rr*2*sizeof(*hits));uint64_t*blocks=NULL;uint32_t*selected=malloc((size_t)rr*4);
    uint32_t sn=0,pn=0,hn=0,used=0;uint64_t block_count=0;
    if(!seeds||!pages||!hits||!selected){rc=-3;goto done;}
    for(uint32_t k=0;k<x->m.K;k++){
        Hit h={doti8(q8,x->anchors+(size_t)k*x->m.input,x->m.input)*x->scales[k]*qscale,k};
        if(sn<probes)heap_push(seeds,&sn,h,0);else if(better(h,seeds[0])){heap_pop(seeds,&sn,0);heap_push(seeds,&sn,h,0);}
    }
    qsort(seeds,sn,sizeof(*seeds),pg_directory_id_cmp);
    for(uint32_t i=0;i<sn;i++)block_count+=d->offsets[seeds[i].id+1]-d->offsets[seeds[i].id];
    if(block_count>SIZE_MAX/sizeof(*blocks)){rc=-3;goto done;}
    blocks=malloc((size_t)block_count*sizeof(*blocks));if(block_count&&!blocks){rc=-3;goto done;}
    uint64_t at=0;for(uint32_t i=0;i<sn;i++)for(uint64_t b=d->offsets[seeds[i].id];b<d->offsets[seeds[i].id+1];b++)blocks[at++]=b;
    if(++x->epoch>=0x80000000u){memset(x->cache,0,sizeof(x->cache));x->epoch=1;}
    st->route_ms=now_ms()-began;
    uint64_t offsets[64];uint32_t sizes[64];uint32_t last_cell=UINT32_MAX;PgScoreCache*cache=NULL;
    for(uint64_t first=0;first<block_count;){
        int n=0;while(first<block_count&&n<64){
            offsets[n]=blocks[first]*PG_DIRECTORY_BLOCK;sizes[n]=PG_DIRECTORY_BLOCK;
            if(first+1<block_count&&blocks[first+1]==blocks[first]+1){sizes[n]+=PG_DIRECTORY_BLOCK;first++;}
            first++;n++;
        }
        double t=now_ms();if(pg_batch(x,d->fd,offsets,sizes,NULL,n)){rc=-4;goto done;}
        st->read_ms+=now_ms()-t;st->rounds++;t=now_ms();
        for(int j=0;j<n;j++){
            st->bytes+=sizes[j];
            for(uint32_t off=0;off<sizes[j];off+=PG_DIRECTORY_BLOCK){
                uint8_t*data=x->io+(size_t)j*PG_SIZE+off;PgDirectoryHead*h=(PgDirectoryHead*)data;
                uint64_t crc=h->checksum;h->checksum=0;
                uint64_t block_id=(offsets[j]+off)/PG_DIRECTORY_BLOCK;
                if(crc!=XXH64(data,PG_DIRECTORY_BLOCK,0)||h->cell>=x->m.K||!h->count||h->count>PG_DIRECTORY_CAP||
                   block_id<d->offsets[h->cell]||block_id>=d->offsets[h->cell+1]||
                   h->first_page!=x->ranges[h->cell]+(block_id-d->offsets[h->cell])*PG_DIRECTORY_CAP||
                   h->first_page+h->count>x->ranges[h->cell+1]){rc=-5;goto done;}
                if(last_cell!=h->cell){cache=pg_weights(x,h->cell,qn,qr);last_cell=h->cell;}
                PgEdge*entries=(PgEdge*)(data+sizeof(*h));
                for(uint32_t i=0;i<h->count;i++){
                    PgEdge*e=entries+i;if(e->cell!=h->cell||e->page!=h->first_page+i){rc=-5;goto done;}
                    float score=(2*score_tq1(e->code,cache->weights,64,512)-cache->sum)*cache->scale*h2f(e->gain)+h2f(e->beta)*cache->qa;
                    Hit v={score,e->page};if(pn<page_budget)heap_push(pages,&pn,v,0);
                    else if(better(v,pages[0])){heap_pop(pages,&pn,0);heap_push(pages,&pn,v,0);}st->neighbors++;
                }
            }
        }st->score_ms+=now_ms()-t;
    }
    /* Physical ordering preserves the chosen set and reuses one weight vector
     * for every adjacent page belonging to a cell, without graph-edge misses. */
    qsort(pages,pn,sizeof(*pages),pg_directory_id_cmp);last_cell=UINT32_MAX;cache=NULL;
    for(uint32_t first=0;first<pn;first+=64){
        uint32_t n=pn-first;if(n>64)n=64;
        for(uint32_t j=0;j<n;j++){offsets[j]=(uint64_t)pages[first+j].id*PG_SIZE;sizes[j]=PG_SIZE;}
        double t=now_ms();if(pg_batch(x,x->fd,offsets,sizes,NULL,(int)n)){rc=-6;goto done;}
        st->read_ms+=now_ms()-t;st->rounds++;st->pages+=n;st->bytes+=(uint64_t)n*PG_SIZE;t=now_ms();
        for(uint32_t j=0;j<n;j++){
            uint8_t*data=x->io+(size_t)j*PG_SIZE;PgHead*h=(PgHead*)data;uint64_t crc=h->checksum;h->checksum=0;
            uint32_t page=pages[first+j].id;
            if(crc!=XXH64(data,PG_SIZE,0)||h->cell>=x->m.K||h->count>PG_CAP||h->degree>PG_EDGES||
               page<x->ranges[h->cell]||page>=x->ranges[h->cell+1]){rc=-7;goto done;}
            if(x->truth_enabled)for(uint32_t i=0;i<h->count;i++)x->diagnostics[0]|=pg_truth_mask(x,pg_u32(data+sizeof(*h)+(size_t)i*84));
            if(last_cell!=h->cell){cache=pg_weights(x,h->cell,qn,qr);last_cell=h->cell;}
            for(uint32_t i=0;i<h->count;i++){
                uint8_t*r=data+sizeof(*h)+(size_t)i*84;uint16_t b,g;memcpy(&b,r+12,2);memcpy(&g,r+14,2);
                int s=2*score_tq1(r+16,cache->weights,64,512)-cache->sum;
                float score=s*cache->scale*h2f(g)+h2f(b)*cache->qa;
                pg_offer(hits,&hn,rr*2,(PgCandidate){pg_u32(r),pg_u64(r+4),score});
            }st->scored+=h->count;
        }st->score_ms+=now_ms()-t;
    }
    qsort(hits,hn,sizeof(*hits),pg_cand_cmp);
    for(uint32_t i=0;i<hn&&used<rr;i++){
        int duplicate=0;for(uint32_t j=0;j<used;j++)if(hits[selected[j]].id==hits[i].id){duplicate=1;break;}
        if(!duplicate)selected[used++]=i;
    }
    if(x->truth_enabled)for(uint32_t i=0;i<used;i++)x->diagnostics[1]|=pg_truth_mask(x,hits[selected[i]].id);
    double t=now_ms();Hit final[10];uint32_t finaln=0;
    for(uint32_t first=0;first<used;first+=64){
        uint32_t n=used-first;if(n>64)n=64;uint32_t minimum[64];
        for(uint32_t j=0;j<n;j++){
            uint64_t pos=hits[selected[first+j]].offset+80;offsets[j]=pos&~UINT64_C(4095);
            minimum[j]=(uint32_t)(pos-offsets[j])+1024*4;sizes[j]=(minimum[j]+4095)&~4095u;
        }
        if(pg_batch(x,x->log,offsets,sizes,minimum,(int)n)){rc=-8;goto done;}
        for(uint32_t j=0;j<n;j++){
            PgCandidate*c=hits+selected[first+j];uint64_t pos=c->offset+80;
            float score=dotf(qn,(float*)(x->io+(size_t)j*PG_SIZE+pos-offsets[j]),1024);Hit v={score,c->id};
            if(finaln<10)heap_push(final,&finaln,v,0);else if(better(v,final[0])){heap_pop(final,&finaln,0);heap_push(final,&finaln,v,0);}
            st->rerank_bytes+=sizes[j];
        }st->rerank_reads+=n;
    }
    qsort(final,finaln,sizeof(*final),compare);for(uint32_t i=0;i<finaln;i++){out[i]=final[i].id;values[i]=final[i].score;}
    st->rerank_ms=now_ms()-t;rc=(int)finaln;
done:
    st->total_ms=now_ms()-began;
    st->owned_bytes=d->owned+(uint64_t)probes*sizeof(*seeds)+(uint64_t)page_budget*sizeof(*pages)+
                    (uint64_t)rr*2*sizeof(*hits)+(uint64_t)rr*4+block_count*sizeof(*blocks);
    free(seeds);free(pages);free(hits);free(selected);free(blocks);return rc;
}
