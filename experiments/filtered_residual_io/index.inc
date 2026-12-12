/* Native-endian v1 sidecar (little endian only). 4096-byte header, padded ID
 * pages, XXH64 page hashes. The local source inode/mtime/ctime and topology
 * fingerprint bind the sidecar to one immutable residual file. Open does not
 * scan the source: the offline builder validates every ID, queries verify all
 * ID pages and every selected record. Corruption never silently falls back. */
enum { FR_MAGIC,FR_VERSION,FR_PAGE,FR_N,FR_K,FR_DIM,FR_COUNT,FR_FINGERPRINT,
 FR_DEV,FR_INO,FR_SIZE,FR_MTIME,FR_MTIMENS,FR_CTIME,FR_CTIMENS,FR_PADDED,
 FR_PAGES,FR_HASHOFF,FR_TOTAL,FR_HASHHASH,FR_HEADERHASH };
#define FR_MAGIC_VALUE UINT64_C(0x314449524749464d)
static int fr_same(const struct stat*a,const struct stat*b){
 return a->st_dev==b->st_dev&&a->st_ino==b->st_ino&&a->st_size==b->st_size&&
 a->st_mtim.tv_sec==b->st_mtim.tv_sec&&a->st_mtim.tv_nsec==b->st_mtim.tv_nsec&&
 a->st_ctim.tv_sec==b->st_ctim.tv_sec&&a->st_ctim.tv_nsec==b->st_ctim.tv_nsec;
}
static int fr_read(int fd,void*p,size_t n,uint64_t off){
 size_t done=0;while(done<n){ssize_t r=pread(fd,(uint8_t*)p+done,n-done,off+done);
 if(r<0&&errno==EINTR)continue;if(r<=0)return -1;done+=(size_t)r;}return 0;
}
static int fr_write(int fd,const void*p,size_t n,uint64_t off){
 size_t done=0;while(done<n){ssize_t r=pwrite(fd,(const uint8_t*)p+done,n-done,off+done);
 if(r<0&&errno==EINTR)continue;if(r<=0)return -1;done+=(size_t)r;}return 0;
}
static uint64_t fr_header_hash(uint64_t*h){uint64_t saved=h[FR_HEADERHASH];h[FR_HEADERHASH]=0;
 uint64_t value=XXH64(h,4096,91);h[FR_HEADERHASH]=saved;return value;}
int anchor_index_experimental_build_ids(AnchorIndex*idx,const char*path){
 uint16_t endian=1;if(*(uint8_t*)&endian!=1||!idx||!path||idx->residual_fd<0||idx->contexts)return -1;
 struct stat before,after;if(fstat(idx->residual_fd,&before))return -1;
 uint64_t count=idx->residual_bytes/72,pages=(count+1023)/1024;
 if(count>UINT64_MAX/4-1024||pages>SIZE_MAX/8)return -1;
 uint64_t h[512]={0};h[FR_MAGIC]=FR_MAGIC_VALUE;h[FR_VERSION]=1;h[FR_PAGE]=4096;
 h[FR_N]=idx->meta.n;h[FR_K]=idx->meta.K;h[FR_DIM]=idx->meta.dim;h[FR_COUNT]=count;
 h[FR_FINGERPRINT]=residual_fingerprint(idx);h[FR_DEV]=before.st_dev;h[FR_INO]=before.st_ino;
 h[FR_SIZE]=before.st_size;h[FR_MTIME]=before.st_mtim.tv_sec;h[FR_MTIMENS]=before.st_mtim.tv_nsec;
 h[FR_CTIME]=before.st_ctim.tv_sec;h[FR_CTIMENS]=before.st_ctim.tv_nsec;
 h[FR_PADDED]=pages*4096;h[FR_PAGES]=pages;h[FR_HASHOFF]=4096+h[FR_PADDED];h[FR_TOTAL]=h[FR_HASHOFF]+pages*8;
 uint64_t*hashes=calloc(pages?pages:1,8);uint8_t*records=malloc(72*1024);uint32_t ids[1024];
 if(!hashes||!records){free(hashes);free(records);return -2;}
 int fd=open(path,O_CREAT|O_EXCL|O_RDWR,0600),rc=-1;if(fd<0)goto done;
 /* Header is written last. Interrupted outputs are retained, never admitted. */
 for(uint64_t page=0;page<pages;page++){
  uint64_t n=count-page*1024;if(n>1024)n=1024;memset(ids,0,sizeof(ids));
  if(fr_read(idx->residual_fd,records,n*72,page*1024*72))goto done;
  for(uint64_t j=0;j<n;j++){memcpy(ids+j,records+j*72,4);if(ids[j]>=(uint64_t)idx->meta.n)goto done;}
  hashes[page]=XXH64(ids,4096,page);if(fr_write(fd,ids,4096,4096+page*4096))goto done;
 }
 if(fstat(idx->residual_fd,&after)||!fr_same(&before,&after))goto done;
 h[FR_HASHHASH]=XXH64(hashes,pages*8,37);h[FR_HEADERHASH]=fr_header_hash(h);
 if(fr_write(fd,hashes,pages*8,h[FR_HASHOFF])||fr_write(fd,h,4096,0)||fsync(fd))goto done;
 rc=0;
 done:if(fd>=0)close(fd);free(hashes);free(records);return rc;
}
int anchor_index_experimental_enable_ids(AnchorIndex*idx,const char*path){
 uint16_t endian=1;if(*(uint8_t*)&endian!=1||!idx||!path||idx->residual_fd<0||idx->contexts||idx->filtered_ids)return -1;
 FilteredResidualIndex*f=calloc(1,sizeof(*f));if(!f)return -2;f->fd=f->direct_fd=-1;
 f->fd=open(path,O_RDONLY);uint64_t*h=f->header;
 if(f->fd<0||fr_read(f->fd,h,4096,0)||fstat(f->fd,&f->sidecar_identity)||fstat(idx->residual_fd,&f->identity))goto fail;
 uint64_t count=idx->residual_bytes/72,pages=(count+1023)/1024;
 if(h[FR_MAGIC]!=FR_MAGIC_VALUE||h[FR_VERSION]!=1||h[FR_PAGE]!=4096||h[FR_HEADERHASH]!=fr_header_hash(h)||
 h[FR_N]!=(uint64_t)idx->meta.n||h[FR_K]!=(uint64_t)idx->meta.K||h[FR_DIM]!=(uint64_t)idx->meta.dim||
 h[FR_COUNT]!=count||h[FR_FINGERPRINT]!=residual_fingerprint(idx)||h[FR_DEV]!=(uint64_t)f->identity.st_dev||
 h[FR_INO]!=(uint64_t)f->identity.st_ino||h[FR_SIZE]!=(uint64_t)f->identity.st_size||
 h[FR_MTIME]!=(uint64_t)f->identity.st_mtim.tv_sec||h[FR_MTIMENS]!=(uint64_t)f->identity.st_mtim.tv_nsec||
 h[FR_CTIME]!=(uint64_t)f->identity.st_ctim.tv_sec||h[FR_CTIMENS]!=(uint64_t)f->identity.st_ctim.tv_nsec||
 h[FR_PAGES]!=pages||h[FR_PADDED]!=pages*4096||h[FR_HASHOFF]!=4096+pages*4096||
 h[FR_TOTAL]!=h[FR_HASHOFF]+pages*8||h[FR_TOTAL]!=(uint64_t)f->sidecar_identity.st_size||pages>SIZE_MAX/8)goto fail;
 f->page_hashes=malloc(pages?pages*8:8);if(!f->page_hashes)goto fail;
 if(fr_read(f->fd,f->page_hashes,pages*8,h[FR_HASHOFF])||h[FR_HASHHASH]!=XXH64(f->page_hashes,pages*8,37))goto fail;
 f->direct_fd=open(path,O_RDONLY|O_DIRECT);idx->filtered_ids=f;return 0;
 fail:if(f->fd>=0)close(f->fd);if(f->direct_fd>=0)close(f->direct_fd);free(f->page_hashes);free(f);return -1;
}
int anchor_query_experimental_filtered_ids(AnchorQuery*c,int enable){
 if(!c||c->failed||(enable!=0&&enable!=1)||(enable&&!c->index->filtered_ids))return -1;
 if(!enable){FilteredResidualQuery*f=&c->filtered_ids;free(f->ids);free(f->pages);
  f->ids=f->pages=NULL;f->capacity=f->page_capacity=0;f->stats[0]=0;}
 c->filtered_ids.enabled=enable;return 0;
}
int anchor_query_experimental_filtered_ids_stats(AnchorQuery*c,uint64_t out[11]){
 if(!c||!out)return -1;memcpy(out,c->filtered_ids.stats,sizeof(c->filtered_ids.stats));return 0;
}

int anchor_query_experimental_filtered_candidate_signature(AnchorQuery*c,uint64_t out[4]){
 if(!c||!out)return -1;memcpy(out,c->filtered_ids.candidate_signature,sizeof(c->filtered_ids.candidate_signature));return 0;
}
