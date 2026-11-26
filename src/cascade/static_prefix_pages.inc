#ifndef FISSION_STATIC_PREFIX_PAGES_INCLUDED
#define FISSION_STATIC_PREFIX_PAGES_INCLUDED
/* Optional immutable checksums for selective prefix-page reads. The source
 * prefix is never rewritten. Construction verifies every existing cell digest
 * before publishing digests for all aligned pages, including cell padding.
 * A sparse query validates read pages only, not the unvisited part of a cell.
 */
#define SC_PREFIX_PAGE_MAGIC UINT64_C(0x3150475053434946)
typedef struct {
    uint64_t magic,version,fingerprint,prefix_device,prefix_inode,prefix_bytes;
    uint64_t prefix_mtime_sec,prefix_mtime_nsec,page_count,file_bytes,checksum;
} ScPrefixPageHeader;
typedef struct {
    RcIndex*owner;
    ScPrefixPageHeader h;
    uint64_t*checksums;
} ScPrefixPages;
_Static_assert(sizeof(ScPrefixPageHeader)==88,"prefix page sidecar header");

static uint64_t scpp_hash(ScPrefixPageHeader h,const uint64_t*checksums){
    h.checksum=0;
    uint64_t hash=XXH64(&h,sizeof(h),0);
    return XXH64(checksums,(size_t)h.page_count*8,hash);
}
static int scpp_source_matches(const ScPrefixPageHeader*h,const struct stat*s){
    return h->prefix_device==(uint64_t)s->st_dev&&h->prefix_inode==(uint64_t)s->st_ino&&
        h->prefix_bytes==(uint64_t)s->st_size&&h->prefix_mtime_sec==(uint64_t)s->st_mtim.tv_sec&&
        h->prefix_mtime_nsec==(uint64_t)s->st_mtim.tv_nsec;
}
void sc_prefix_pages_close(void*ptr){
    ScPrefixPages*p=ptr;if(!p)return;free(p->checksums);free(p);
}
int sc_prefix_pages_info(void*ptr,uint64_t out[3]){
    ScPrefixPages*p=ptr;if(!p||!out)return -1;
    out[0]=p->h.page_count;out[1]=sizeof(*p)+p->h.page_count*8;out[2]=p->h.file_bytes;return 0;
}
void*sc_prefix_pages_open(void*index,const char*path){
    RcIndex*x=index;if(!x||x->m.magic!=SC_MAGIC||!path)return NULL;
    ScPrefixPages*p=calloc(1,sizeof(*p));if(!p)return NULL;p->owner=sc_owner(x);
    int fd=open(path,O_RDONLY|O_CLOEXEC);struct stat sidecar,source,after;
    if(fd<0||fstat(fd,&sidecar)||fstat(x->prefix,&source)||pg_read(fd,&p->h,sizeof(p->h),0))goto bad;
    ScPrefixPageHeader*h=&p->h;
    if(h->magic!=SC_PREFIX_PAGE_MAGIC||h->version!=1||h->prefix_bytes!=x->m.prefix_bytes||
       !h->prefix_bytes||h->prefix_bytes%4096||h->page_count!=h->prefix_bytes/4096||
       h->page_count>SIZE_MAX/8||h->page_count>(UINT64_MAX-sizeof(*h))/8||
       h->file_bytes!=sizeof(*h)+h->page_count*8||h->file_bytes!=(uint64_t)sidecar.st_size||
       !scpp_source_matches(h,&source)||h->fingerprint!=scc_fingerprint(x))goto bad;
    p->checksums=malloc((size_t)h->page_count*8);
    if(!p->checksums||pg_read(fd,p->checksums,(size_t)h->page_count*8,sizeof(*h))||
       scpp_hash(*h,p->checksums)!=h->checksum||fstat(x->prefix,&after)||!sc_same_stat(&source,&after))goto bad;
    close(fd);return p;
bad:
    if(fd>=0)close(fd);sc_prefix_pages_close(p);return NULL;
}

int sc_prefix_pages_build(void*index,const char*output){
    RcIndex*x=index;if(!x||x->m.magic!=SC_MAGIC||!output||!x->m.prefix_bytes||
       x->m.prefix_bytes%4096||x->m.prefix_bytes/4096>SIZE_MAX/8)return -1;
    struct stat existing,before,after;
    if(!lstat(output,&existing)){errno=EEXIST;return -1;}if(errno!=ENOENT)return -1;
    if(fstat(x->prefix,&before)||(uint64_t)before.st_size!=x->m.prefix_bytes)return -1;
    ScPrefixPageHeader h={.magic=SC_PREFIX_PAGE_MAGIC,.version=1,.fingerprint=scc_fingerprint(x),
        .prefix_device=(uint64_t)before.st_dev,.prefix_inode=(uint64_t)before.st_ino,
        .prefix_bytes=x->m.prefix_bytes,.prefix_mtime_sec=(uint64_t)before.st_mtim.tv_sec,
        .prefix_mtime_nsec=(uint64_t)before.st_mtim.tv_nsec,.page_count=x->m.prefix_bytes/4096};
    if(h.page_count>(UINT64_MAX-sizeof(h))/8)return -1;
    h.file_bytes=sizeof(h)+h.page_count*8;
    uint64_t*checksums=malloc((size_t)h.page_count*8);uint8_t*buffer=NULL;
    char*tmp=NULL;int out=-1,rc=-1;uint64_t maximum=0,next=0;
    for(uint32_t k=0;k<x->m.K;k++){
        RcCell*c=x->cells+k;uint64_t bytes=rc_align((uint64_t)c->count*sizeof(RcPrefix));
        if(c->prefix!=next||bytes>x->m.prefix_bytes-next)goto done;
        next+=bytes;if(bytes>maximum)maximum=bytes;
    }
    if(next!=h.prefix_bytes||!maximum||maximum>RC_BUFFER||!checksums||
       posix_memalign((void**)&buffer,4096,(size_t)maximum))goto done;
    for(uint32_t k=0;k<x->m.K;k++){
        RcCell*c=x->cells+k;uint64_t bytes=rc_align((uint64_t)c->count*sizeof(RcPrefix));
        if(!bytes)continue;
        if(pg_read(x->prefix,buffer,(size_t)bytes,c->prefix)||
           XXH64(buffer,(size_t)c->count*sizeof(RcPrefix),k)!=c->checksum)goto done;
        for(uint64_t offset=0;offset<bytes;offset+=4096){
            uint64_t page=(c->prefix+offset)/4096;
            checksums[page]=XXH64(buffer+offset,4096,page);
        }
    }
    if(fstat(x->prefix,&after)||!sc_same_stat(&before,&after))goto done;
    h.checksum=scpp_hash(h,checksums);
    if(asprintf(&tmp,"%s.tmp.XXXXXX",output)<0)goto done;
    out=mkstemp(tmp);if(out<0||pg_write(out,&h,sizeof(h),0)||
       pg_write(out,checksums,(size_t)h.page_count*8,sizeof(h))||fsync(out))goto done;
    if(fstat(x->prefix,&after)||!sc_same_stat(&before,&after)||link(tmp,output))goto done;
    char*parent=strdup(output);if(!parent)goto done;char*slash=strrchr(parent,'/');
    if(slash){if(slash==parent)slash[1]=0;else *slash=0;}else strcpy(parent,".");
    int directory=open(parent,O_RDONLY|O_DIRECTORY|O_CLOEXEC);free(parent);
    if(directory<0)goto done;int synced=fsync(directory);close(directory);if(synced)goto done;rc=0;
done:
    if(out>=0)close(out);if(tmp){unlink(tmp);free(tmp);}free(buffer);free(checksums);return rc;
}

/* One byte per page in the caller's bounded cell scratch. Mark both ends of a
 * record: a 36-byte (or 20/52/68-byte) record can straddle a page boundary. */
static int scpp_mask_pages(const uint8_t*mask,uint32_t count,uint8_t*wanted,uint32_t capacity){
    uint64_t bytes=(uint64_t)count*sizeof(RcPrefix),pages=rc_align(bytes)/4096;
    if(pages>capacity||pages>INT_MAX||((!mask||!wanted)&&count))return -1;
    if(!count)return 0;memset(wanted,0,(size_t)pages);int found=0;
    for(uint32_t j=0;j<count;j++)if(mask[j]){
        uint64_t first=(uint64_t)j*sizeof(RcPrefix)/4096;
        uint64_t last=((uint64_t)(j+1)*sizeof(RcPrefix)-1)/4096;
        if(!wanted[first]){wanted[first]=1;found++;}
        if(!wanted[last]){wanted[last]=1;found++;}
    }
    return found;
}
static int scpp_verify_page(const ScPrefixPages*p,uint64_t page,const void*data){
    if(!p||!data||page>=p->h.page_count)return -1;
    return XXH64(data,4096,page)==p->checksums[page]?0:-1;
}
#endif
