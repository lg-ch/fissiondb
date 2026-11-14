/* Minimal read-only fixture loader for a fully checkpointed, append-only corpus.
 * Deliberately bypasses opening/recovery, which would rewrite derived rows.
 * Uses the real production search, checksums, IO pipeline and rerank functions.
 * NOT a general collection opener: no mutations, overrides, deletes or filters.
 */
#include "../../src/anchor_live.c"
AnchorLive*pg_ro_live_open(const char*root,uint32_t native,const AnchorFissionOps*ops){
    char path[4096];snprintf(path,sizeof(path),"%s/live/fission.state",root);int fd=open(path,O_RDONLY);struct stat s;
    if(fd<0||fstat(fd,&s))return NULL;uint8_t*data=malloc(s.st_size);if(!data||read_all(fd,data,s.st_size,0))return NULL;close(fd);
    FissionHeader*h=(FissionHeader*)data;
    if(h->version!=2||h->dim!=1024||native>1024||h->K>UINT32_MAX||h->J>UINT32_MAX||s.st_size!=(off_t)(128+h->K*(12+h->dim+4)+h->J*8+8))return NULL;
    uint64_t checksum;memcpy(&checksum,data+s.st_size-8,8);if(XXH64(data,s.st_size-8,0)!=checksum)return NULL;
    AnchorLive*l=calloc(1,sizeof(*l));LiveFission*f=calloc(1,sizeof(*f));if(!l||!f)return NULL;l->fission=f;l->dim=h->dim;l->count=h->records;l->base_n=0;l->end=h->end;
    f->K=h->K;f->J=h->J;f->layout_version=2;f->active=FISSION_NONE;f->ops=*ops;f->ops.center_dim=native;
    f->cells=malloc(h->K*12);f->centers=malloc(h->K*native);f->scales=malloc(h->K*4);f->chunks=malloc(h->J*8);l->deleted=roaring_bitmap_create();
    if(!f->cells||!f->centers||!f->scales||!f->chunks||!l->deleted)return NULL;
    memcpy(f->cells,data+128,h->K*12);uint8_t*a=data+128+h->K*12;
    for(uint32_t k=0;k<h->K;k++)memcpy(f->centers+(size_t)k*native,a+(size_t)k*h->dim,native);
    memcpy(f->scales,a+h->K*h->dim,h->K*4);memcpy(f->chunks,a+h->K*(h->dim+4),h->J*8);
    snprintf(path,sizeof(path),"%s/live/fission.codes",root);f->fd=open(path,O_RDONLY);f->direct_fd=open(path,O_RDONLY|O_DIRECT);
    snprintf(path,sizeof(path),"%s/live/live.log",root);l->log_fd=open(path,O_RDONLY);if(f->fd<0||f->direct_fd<0||l->log_fd<0)return NULL;
    struct stat log,code;if(fstat(l->log_fd,&log)||fstat(f->fd,&code)||h->end!=(uint64_t)log.st_size||h->log_device!=(uint64_t)log.st_dev||h->log_inode!=(uint64_t)log.st_ino||h->code_device!=(uint64_t)code.st_dev||h->code_inode!=(uint64_t)code.st_ino)return NULL;
    if(read_all(l->log_fd,&l->header,sizeof(l->header),0)||l->header.base_n!=0||l->header.dim!=h->dim)return NULL;
    free(data);return l;
}
void pg_ro_live_evict(AnchorLive*l){posix_fadvise(l->log_fd,0,0,POSIX_FADV_DONTNEED);posix_fadvise(l->fission->fd,0,0,POSIX_FADV_DONTNEED);}
void pg_ro_live_free(AnchorLive*l){if(!l)return;LiveFission*f=l->fission;close(l->log_fd);close(f->fd);close(f->direct_fd);free(f->cells);free(f->centers);free(f->scales);free(f->chunks);free(f);roaring_bitmap_free(l->deleted);free(l);}
