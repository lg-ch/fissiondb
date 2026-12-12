/* Exact filtered page selection. ID and code waves are bounded and drained
 * before reuse. This first implementation deliberately does not overlap waves;
 * any timing claim must be measured, since selective IO can trade bytes for IOPS. */
static int fr_eligible(const AnchorQuery*c,uint32_t id){
#ifdef FISSIONDB_EXPERIMENTAL_FROZEN_FILTER_MASK
 if(c->frozen_filter_active)return !!(c->frozen_filter_mask[id>>6]&(UINT64_C(1)<<(id&63)));
#endif
 return !anchor_live_is_deleted(c->index->live,id)&&!anchor_live_is_overridden(c->index->live,id)&&
 (!c->allowed||roaring_bitmap_contains(c->allowed,id));
}
static int fr_wave(AnchorQuery*c,ResidualBatch*b,int fd,AnchorStats*st){
 if(!b->n)return 0;
 if(!c->ring_ok||b->pending||io_uring_sq_ready(&c->ring)||io_uring_cq_ready(&c->ring)||
 io_uring_sq_space_left(&c->ring)<(unsigned)b->n)return residual_ring_error(c);
 double t=now_ms();
 for(int j=0;j<b->n;j++){
  struct io_uring_sqe*sqe=io_uring_get_sqe(&c->ring);if(!sqe)return residual_ring_error(c);
  io_uring_prep_read(sqe,fd,b->dst[j],(unsigned)b->len[j],b->off[j]);sqe->user_data=b->expected[j];st->bytes+=b->len[j];
 }
 b->pending=b->n;int submitted=0;
 while(submitted<b->n){int rc=io_uring_submit(&c->ring);if(rc==-EINTR)continue;
  if(rc<=0||rc>b->n-submitted)return residual_ring_error(c);submitted+=rc;}
 st->io_ms+=now_ms()-t;return residual_wait(c,b,st);
}
static void fr_scratch_free(FilteredResidualQuery*f){free(f->ids);free(f->pages);
 f->ids=f->pages=NULL;f->capacity=f->page_capacity=0;f->stats[0]=0;}
static int fr_identity(const AnchorIndex*idx){
 const FilteredResidualIndex*f=idx->filtered_ids;struct stat a,b;
 return !fstat(idx->residual_fd,&a)&&!fstat(f->fd,&b)&&fr_same(&a,&f->identity)&&fr_same(&b,&f->sidecar_identity);
}
/* Return 1 only for an intentional fallback before work. Integrity errors are
 * negative; the public search entry poisons the query context. */
static int fr_read_score(AnchorQuery*c,int probes,ResidualLiveScore*state,int*hn,AnchorStats*st){
 FilteredResidualQuery*f=&c->filtered_ids;const AnchorIndex*idx=c->index;
 if(!f->enabled)return 1;
 if(!c->allowed||!c->res_direct||idx->filtered_ids->direct_fd<0||c->policy_min||c->policy_bytes||c->policy_ms){
  f->stats[2]++;fr_scratch_free(f);return 1;}
 if(!fr_identity(idx)){f->stats[10]++;return -1;}
 uint64_t cap=((c->res_capacity/18+(uint64_t)c->res_width*8192+4095)&~UINT64_C(4095));
 size_t pagecap=c->res_capacity/4096;
 /* Each batch's record bytes fit res_capacity, including alignment padding.
  * Reserve worst-case positions before any reads, so fallback is still clean.
  * The IDs prefix is page aligned; its trailing uint32 positions stay aligned.
  * Residual cell reads are bounded by INT_MAX, so local record offsets fit u32. */
 size_t positioncap=c->res_capacity/72,positionbytes=positioncap*sizeof(uint32_t);
 if(cap>SIZE_MAX-positionbytes||cap+positionbytes>SIZE_MAX-pagecap){f->stats[2]++;fr_scratch_free(f);return 1;}
 uint64_t owned=cap+positionbytes+pagecap;
 uint64_t normal=c->res_capacity*(c->res_overlap?2:1);
 if(normal>c->block_limit||owned>c->block_limit-normal){f->stats[2]++;fr_scratch_free(f);return 1;}
 if(f->capacity!=cap||f->page_capacity!=pagecap){
  fr_scratch_free(f);if(posix_memalign((void**)&f->ids,4096,cap+positionbytes)){f->stats[2]++;return 1;}
  f->pages=malloc(pagecap?pagecap:1);if(!f->pages){fr_scratch_free(f);f->stats[2]++;return 1;}
  f->capacity=cap;f->page_capacity=pagecap;f->stats[0]=owned;
 }
 uint32_t*positions=(uint32_t*)(f->ids+cap);
 f->stats[1]++;
 int first=0;
 while(first<probes){
  ResidualBatch b={0},ids={0};uint32_t*expected_ids[256]={0};size_t selected_ends[256]={0},selected=0;
  int rc=residual_prepare(c,&b,first,probes,c->res_buffer[0]);if(rc)return rc;
  uint64_t used=0;memset(f->pages,0,pagecap);
  for(int j=0;j<b.end-b.first;j++){
   if(!b.count[j])continue;
   uint32_t cell=c->cand[first+j].id;
   uint64_t off=4096+idx->offs[cell]/residual_source_entry(idx)*4;
   uint64_t len=(b.count[j]*4+(off&4095)+4095)&~UINT64_C(4095);
   if(used>cap||len>cap-used)return -2;
   int r=ids.n++;ids.off[r]=off&~UINT64_C(4095);ids.len[r]=ids.expected[r]=len;ids.dst[r]=f->ids+used;
   expected_ids[j]=(uint32_t*)(f->ids+used+(off&4095));used+=len;
   f->stats[3]++;f->stats[4]+=len;f->stats[5]+=b.count[j];
  }
  if(fr_wave(c,&ids,idx->filtered_ids->direct_fd,st))return -1;
  double prepare_start=now_ms();
  for(int r=0;r<ids.n;r++)for(uint64_t off=0;off<ids.len[r];off+=4096){
   uint64_t page=(ids.off[r]+off-4096)/4096;
   if(page>=idx->filtered_ids->header[FR_PAGES]||XXH64(ids.dst[r]+off,4096,page)!=idx->filtered_ids->page_hashes[page]){
    f->stats[10]++;return -1;}
  }
  for(int j=0;j<b.end-b.first;j++){
   for(uint64_t e=0;e<b.count[j];e++){
    uint32_t id=expected_ids[j][e];if(id>=(uint64_t)idx->meta.n){f->stats[10]++;return -1;}
    uint8_t*p=b.records[j]+e*72;
    if(fr_eligible(c,id)){
     if(selected>=positioncap)return -2;
     positions[selected++]=(uint32_t)e;
     size_t off=(size_t)(p-c->res_buffer[0]);
     f->pages[off/4096]=f->pages[(off+71)/4096]=1;
    }
   }
   selected_ends[j]=selected;
  }
  st->score_ms+=now_ms()-prepare_start;
  ResidualBatch reads={0};
  for(int r=0;r<b.n;r++){
   size_t start=(size_t)(b.dst[r]-c->res_buffer[0])/4096,total=b.len[r]/4096;
   for(size_t p=0;p<total;){
    if(!f->pages[start+p]){f->stats[9]++;p++;continue;}
    size_t begin=p;p=fr_selected_span_end(f->pages+start,total,begin);
    /* Count every requested page, including deliberately traversed holes. */
    f->stats[8]+=p-begin;
    int i=reads.n++;reads.off[i]=b.off[r]+begin*4096;reads.len[i]=(p-begin)*4096;
    reads.expected[i]=reads.len[i];if(reads.expected[i]>idx->residual_bytes-reads.off[i])reads.expected[i]=idx->residual_bytes-reads.off[i];
    reads.dst[i]=b.dst[r]+begin*4096;f->stats[6]++;f->stats[7]+=reads.len[i];
    if(reads.n==256){if(fr_wave(c,&reads,idx->residual_direct_fd,st))return -1;reads.n=0;}
   }
  }
  if(fr_wave(c,&reads,idx->residual_direct_fd,st))return -1;
  prepare_start=now_ms();
  /* The first scan retained only eligible positions in cell/record order.
   * Never rescan all IDs or reevaluate the filter here. The native search
   * holds the index snapshot lock throughout both phases. */
  selected=0;
  for(int j=0;j<b.end-b.first;j++){
   uint32_t cell=c->cand[first+j].id;st->entries+=b.count[j];
#ifdef FISSIONDB_EXPERIMENTAL_FROZEN_FILTER_MASK
   c->frozen_filter_stats[c->frozen_filter_active?4:5]+=b.count[j];
#endif
   for(;selected<selected_ends[j];selected++){
    uint32_t e=positions[selected],id=expected_ids[j][e];
    const uint8_t*p=b.records[j]+e*72;uint32_t actual;memcpy(&actual,p,4);
    if(actual!=id){f->stats[10]++;return -1;}
    anchor_trace_mark(c,id,0);float value=residual_score_live(state,cell,p+4);
    if(!isfinite(value))return -1;
    residual_heap(c->heap,hn,idx->meta.M*c->rerank,(ScId){value,id});
   }
  }
  st->score_ms+=now_ms()-prepare_start;
  first=b.end;c->policy_used=first;
 }
 if(!fr_identity(idx)){f->stats[10]++;return -1;}return 0;
}
