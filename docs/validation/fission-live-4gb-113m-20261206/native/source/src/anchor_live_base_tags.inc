/* Immutable base metadata: sorted keys in bounded RAM, portable Roaring on disk.
 * Mutations remain in live.log; metadata_replaced hides all base tags for a
 * replaced/deleted base ID. No frozen vector or metadata source is writable. */
#define BASE_TAG_INDEX_LIMIT (UINT64_C(64)*1024*1024)
#define BASE_TAG_PAYLOAD_LIMIT (UINT64_C(512)*1024*1024)
typedef struct {
    char magic[8];
    uint64_t version,base_n,fingerprint,count,index_bytes,index_hash;
    uint64_t payload_bytes,file_bytes,header_hash;
} BaseTagHeader;
typedef struct {char key[256];uint64_t offset,size,checksum;} BaseTagEntry;
typedef struct {uint64_t offset;uint32_t entry;} BaseTagOrder;
struct BaseTags {
    int fd;
    BaseTagHeader header;
    BaseTagEntry* entries;
    BaseTagOrder* order;
};
_Static_assert(sizeof(BaseTagHeader)==80 && sizeof(BaseTagEntry)==280,"base tag layout");

static int base_tag_order_compare(const void*aa,const void*bb){
    const BaseTagOrder*a=aa,*b=bb;
    if(a->offset!=b->offset)return a->offset>b->offset?1:-1;
    return(a->entry>b->entry)-(a->entry<b->entry);
}
static void base_tags_close(AnchorLive*l){
    BaseTags*b=l->base_tags;if(!b)return;
    if(b->fd>=0)close(b->fd);
    free(b->entries);free(b->order);free(b);l->base_tags=NULL;
}
static int base_tags_open(AnchorLive*l){
    uint16_t endian=1;if(*(uint8_t*)&endian!=1)return -1;
    int fd=openat(l->dir_fd,"base-tags.bin",O_RDONLY|O_NOFOLLOW);
    if(fd<0)return errno==ENOENT?0:-1;
    BaseTags*b=calloc(1,sizeof(*b));if(!b){close(fd);return -1;}
    b->fd=fd;l->base_tags=b;BaseTagHeader*h=&b->header;struct stat st;
    if(fstat(fd,&st)||!S_ISREG(st.st_mode)||st.st_size<(off_t)sizeof(*h)||
       read_all(fd,h,sizeof(*h),0)||memcmp(h->magic,"FISBTG01",8)||h->version!=1||
       h->base_n!=l->base_n||h->fingerprint!=l->header.fingerprint||
       !h->header_hash||h->header_hash!=XXH64(h,72,0)||
       h->index_bytes>BASE_TAG_INDEX_LIMIT||h->count>BASE_TAG_INDEX_LIMIT/sizeof(BaseTagEntry)||
       h->index_bytes!=h->count*sizeof(BaseTagEntry)||h->file_bytes!=(uint64_t)st.st_size||
       h->file_bytes<sizeof(*h)+h->index_bytes||
       h->payload_bytes!=h->file_bytes-sizeof(*h)-h->index_bytes)goto fail;
    b->entries=malloc(h->index_bytes?h->index_bytes:1);
    b->order=malloc(h->count?h->count*sizeof(*b->order):1);
    if(!b->entries||!b->order||read_all(fd,b->entries,h->index_bytes,sizeof(*h))||
       XXH64(b->entries,h->index_bytes,0)!=h->index_hash)goto fail;
    for(uint64_t i=0;i<h->count;i++){
        BaseTagEntry*e=b->entries+i;size_t n=strnlen(e->key,256);
        if(!key_valid(e->key)||n==256||(i&&strcmp(b->entries[i-1].key,e->key)>=0)||
           e->offset<sizeof(*h)+h->index_bytes||e->offset>h->file_bytes||
           !e->size||e->size>BASE_TAG_PAYLOAD_LIMIT||e->size>h->file_bytes-e->offset)goto fail;
        for(size_t j=n+1;j<256;j++)if(e->key[j])goto fail;
        b->order[i]=(BaseTagOrder){e->offset,(uint32_t)i};
    }
    qsort(b->order,h->count,sizeof(*b->order),base_tag_order_compare);
    for(uint64_t i=1;i<h->count;i++){
        BaseTagEntry*a=b->entries+b->order[i-1].entry,*e=b->entries+b->order[i].entry;
        if(e->offset==a->offset){if(e->size!=a->size||e->checksum!=a->checksum)goto fail;}
        else if(e->offset<a->offset+a->size)goto fail;
    }
    return 0;
fail:base_tags_close(l);return -1;
}
static const BaseTagEntry*base_tag_find(const AnchorLive*l,const char*key){
    const BaseTags*b=l?l->base_tags:NULL;if(!b)return NULL;
    uint64_t low=0,high=b->header.count;
    while(low<high){uint64_t mid=low+(high-low)/2;int c=strcmp(b->entries[mid].key,key);
        if(c<0)low=mid+1;else high=mid;}
    return low<b->header.count&&!strcmp(b->entries[low].key,key)?b->entries+low:NULL;
}
static roaring_bitmap_t*base_tag_read(const AnchorLive*l,const BaseTagEntry*e){
    char*buffer=malloc(e->size);if(!buffer)return NULL;
    roaring_bitmap_t*bitmap=NULL;
    if(read_all(l->base_tags->fd,buffer,e->size,e->offset)||XXH64(buffer,e->size,0)!=e->checksum||
       roaring_bitmap_portable_deserialize_size(buffer,e->size)!=e->size)goto done;
    bitmap=roaring_bitmap_portable_deserialize_safe(buffer,e->size);
    if(bitmap&&!roaring_bitmap_is_empty(bitmap)&&roaring_bitmap_maximum(bitmap)>=l->base_n){
        roaring_bitmap_free(bitmap);bitmap=NULL;
    }
done:free(buffer);return bitmap;
}
static int base_tag_merge(const AnchorLive*l,const char*key,roaring_bitmap_t*into){
    const BaseTagEntry*e=base_tag_find(l,key);if(!e)return 0;
    roaring_bitmap_t*b=base_tag_read(l,e);if(!b)return -1;
    roaring_bitmap_andnot_inplace(b,l->metadata_replaced);
    roaring_bitmap_or_inplace(into,b);roaring_bitmap_free(b);return 0;
}
static int base_tags_has_prefix(const AnchorLive*l,const char*prefix,size_t n){
    const BaseTags*b=l->base_tags;if(!b)return 0;
    for(uint64_t i=0;i<b->header.count;i++)if(!strncmp(b->entries[i].key,prefix,n)){
        roaring_bitmap_t*ids=base_tag_read(l,b->entries+i);if(!ids)return -1;
        int present=!roaring_bitmap_is_empty(ids);roaring_bitmap_free(ids);
        if(present)return 1;
    }
    return 0;
}
uint64_t anchor_live_base_tags_bytes(const AnchorLive*l){
    const BaseTags*b=l?l->base_tags:NULL;
    return b?sizeof(*b)+b->header.index_bytes+b->header.count*sizeof(*b->order):0;
}
/* Administrative document enumeration scans unique payloads, not the corpus.
 * It is exact and bounded, but deliberately not part of served search latency. */
static int base_tags_page(const AnchorLive*l,const uint32_t*ids,int count,uint32_t*sizes,
                         uint32_t*position,char*dst){
    const BaseTags*b=l->base_tags;if(!b||!count)return 0;
    for(uint64_t i=0;i<b->header.count;){
        const BaseTagEntry*e=b->entries+b->order[i].entry;
        uint64_t end=i+1;while(end<b->header.count&&b->order[end].offset==e->offset)end++;
        roaring_bitmap_t*posting=base_tag_read(l,e);if(!posting)return -1;
        uint8_t present[200];int any=0;
        for(int j=0;j<count;j++)any|=present[j]=!roaring_bitmap_contains(l->metadata_replaced,ids[j])&&roaring_bitmap_contains(posting,ids[j]);
        roaring_bitmap_free(posting);
        if(any)for(uint64_t k=i;k<end;k++){
            const char*key=b->entries[b->order[k].entry].key;size_t length=strlen(key)+1;
            Tag*live=tag_find(l,key);
            for(int j=0;j<count;j++)if(present[j]&&(!live||!roaring_bitmap_contains(live->ids,ids[j]))){
                if(dst){memcpy(dst+position[j],key,length);position[j]+=(uint32_t)length;}
                else {if(length>UINT32_MAX-sizes[j])return -1;sizes[j]+=(uint32_t)length;}
            }
        }
        i=end;
    }
    return 0;
}
/* Copy from the immutable, pinned source fd; publish before the journal which
 * carries its binding. The destination is exclusively new and independently owned. */
static int base_tags_snapshot(const AnchorLive*l,int directory,uint8_t*buffer){
    const BaseTags*b=l->base_tags;if(!b)return 0;
    int fd=openat(directory,"base-tags.bin",O_WRONLY|O_CREAT|O_EXCL|O_NOFOLLOW,0600);
    if(fd<0)return -1;
    int rc=-1;
    for(uint64_t off=0;off<b->header.file_bytes;){
        size_t n=b->header.file_bytes-off<1048576?(size_t)(b->header.file_bytes-off):1048576;
        if(read_all(b->fd,buffer,n,off)||write_all(fd,buffer,n,off))goto done;
        off+=n;
    }
    if(fsync(fd))goto done;
    rc=0;
done:close(fd);return rc;
}
