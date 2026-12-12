/* Two closed banks are advanced in turn. This deliberately does not pretend
 * that ext4 supports cheap CoW snapshots: old journal prefixes are verified,
 * only their new tails are copied, and the complete code arena is compared in
 * bounded chunks. A published reader rebuilds logical metadata/rows, but must
 * load the exact prepared Fission checkpoint without rerouting any vector.
 * A failed export is permanently fail-closed until archived by the caller.
 */
static int generation_owned_target(int source,int target,const char*name){
    struct stat a,b;
    if(fstatat(target,name,&b,AT_SYMLINK_NOFOLLOW))return errno==ENOENT?0:-1;
    if(!S_ISREG(b.st_mode)||b.st_nlink!=1)return -1;
    if(!fstatat(source,name,&a,AT_SYMLINK_NOFOLLOW)&&a.st_dev==b.st_dev&&a.st_ino==b.st_ino)return -1;
    return 0;
}
static int generation_write_state(AnchorLive*l,int dir,int logfd,int codefd,
                                  uint64_t*bytes,uint64_t*digest){
    LiveFission*f=l->fission;struct stat log,code;
    if(fstat(logfd,&log)||fstat(codefd,&code))return -1;
    FissionHeader h={FISSION_MAGIC,2,l->header.fingerprint,log.st_dev,log.st_ino,l->end,
        code.st_dev,code.st_ino,l->dim,f->cap,f->maximum,f->K,f->J,f->splits,f->rewritten,f->records};
    int fd=openat(dir,".generation.state.tmp",O_RDWR|O_CREAT|O_EXCL|O_NOFOLLOW,0600);
    if(fd<0)return -1;
    XXH64_state_t*hash=XXH64_createState();int rc=-1;
    if(!hash||XXH64_reset(hash,0))goto done;
    const void*blocks[]={&h,f->cells,f->centers,f->scales,f->chunks};
    size_t sizes[]={sizeof(h),(size_t)f->K*sizeof(*f->cells),(size_t)f->K*l->dim,
        (size_t)f->K*4,(size_t)f->J*sizeof(*f->chunks)};
    uint64_t off=0;
    for(int i=0;i<5;i++){
        if(i==2){if(fission_centers_io(l,fd,off,hash,1))goto done;}
        else if(write_all(fd,blocks[i],sizes[i],off)||XXH64_update(hash,blocks[i],sizes[i]))goto done;
        off+=sizes[i];
    }
    uint64_t sum=XXH64_digest(hash);
    if(write_all(fd,&sum,8,off)||XXH64_update(hash,&sum,8)||fsync(fd)||
       renameat(dir,".generation.state.tmp",dir,"fission.state"))goto done;
    *bytes=off+8;*digest=XXH64_digest(hash);rc=0;
done:if(hash)XXH64_freeState(hash);close(fd);return rc;
}
static int generation_base_tags(AnchorLive*l,int dir,uint64_t*bytes){
    struct stat src,dst;
    if(!l->base_tags){
        if(!fstatat(dir,"base-tags.bin",&dst,AT_SYMLINK_NOFOLLOW)||errno!=ENOENT)return -1;
        return 0;
    }
    if(fstat(l->base_tags->fd,&src))return -1;
    if(fstatat(dir,"base-tags.bin",&dst,AT_SYMLINK_NOFOLLOW)){
        if(errno!=ENOENT||linkat(l->dir_fd,"base-tags.bin",dir,"base-tags.bin",0)||
           fstatat(dir,"base-tags.bin",&dst,AT_SYMLINK_NOFOLLOW))return -1;
    }
    if(!S_ISREG(dst.st_mode)||src.st_dev!=dst.st_dev||src.st_ino!=dst.st_ino||src.st_size!=dst.st_size)return -1;
    *bytes=(uint64_t)dst.st_size;return 0;
}
/* Test-only interruption leaves durable pending evidence; no production env
 * hook is compiled unless FISSIONDB_TEST_GENERATION_FAILURES is requested. */
static int generation_test_failure(int point){
#ifdef FISSIONDB_TEST_GENERATION_FAILURES
    const char*stop=getenv("FISSIONDB_TEST_GENERATION_STOP");
    if(stop&&atoi(stop)==point)raise(SIGSTOP);
    const char*p=getenv("FISSIONDB_TEST_GENERATION_FAIL");
    if(p&&atoi(p)==point)return -1;
#else
    (void)point;
#endif
    return 0;
}
int anchor_live_experimental_publish_generation(AnchorLive*l,const char*destination,
                                               uint64_t generation,uint64_t out[24]){
    if(!l||!l->fission||l->generation_readonly||!destination||!generation||!out)return -1;
    memset(out,0,24*sizeof(*out));uint64_t began=generation_now(),locked=0;
    int rc=-1,dir=-1,banklock=-1,logfd=-1,codefd=-1,pending=-1,seal_fd=-1;
    uint8_t*source=NULL,*prior=NULL;XXH64_state_t*hash=NULL;
    FissionGenerationSeal old={0},seal={0};struct stat source_log,source_code,bank_log,bank_code,srcdir,dstdir;
    dir=open(destination,O_RDONLY|O_DIRECTORY|O_NOFOLLOW);if(dir<0)goto done;
    if(fstat(l->dir_fd,&srcdir)||fstat(dir,&dstdir)||
       (srcdir.st_dev==dstdir.st_dev&&srcdir.st_ino==dstdir.st_ino))goto done;
    banklock=openat(dir,"live.lock",O_RDWR|O_CREAT|O_NOFOLLOW,0600);
    if(banklock<0||flock(banklock,LOCK_EX|LOCK_NB))goto done;
    int exists=generation_read_seal(dir,&old);if(exists<0||(exists&&old.generation>=generation))goto done;
    const char*owned[]={"live.log","live.rows","fission.codes","fission.state","fission.config","generation.seal"};
    for(unsigned i=0;i<sizeof(owned)/sizeof(*owned);i++)if(generation_owned_target(l->dir_fd,dir,owned[i]))goto done;
    logfd=openat(dir,"live.log",O_RDWR|O_CREAT|O_NOFOLLOW,0600);
    codefd=openat(dir,"fission.codes",O_RDWR|O_CREAT|O_NOFOLLOW,0600);
    if(logfd<0||codefd<0||flock(logfd,LOCK_EX|LOCK_NB)||fstat(logfd,&bank_log)||fstat(codefd,&bank_code))goto done;
    if(exists&&((uint64_t)bank_log.st_dev!=old.log_device||(uint64_t)bank_log.st_ino!=old.log_inode||
       (uint64_t)bank_log.st_size!=old.journal_end||(uint64_t)bank_code.st_dev!=old.code_device||
       (uint64_t)bank_code.st_ino!=old.code_inode||(uint64_t)bank_code.st_size!=old.code_bytes))goto done;
    if(!exists&&(bank_log.st_size||bank_code.st_size))goto done;
    source=malloc(GENERATION_BUFFER);prior=malloc(GENERATION_BUFFER);hash=XXH64_createState();
    if(!source||!prior||!hash)goto done;
    if(exists){
        if(generation_hash_file(logfd,old.journal_end,hash,source)||XXH64_digest(hash)!=old.journal_hash)goto done;
        out[7]=old.journal_end;
        if(generation_validate_file(dir,"fission.codes",old.code_bytes,old.code_hash,old.code_device,old.code_inode)||
           generation_validate_file(dir,"fission.state",old.state_bytes,old.state_hash,0,0))goto done;
        out[9]+=old.code_bytes;
    }
    /* No lock inversion with append pressure waits or the split worker. */
    pthread_mutex_lock(&l->writer_mutex);locked=generation_now();
    live_fission_maintenance_lock(l);pthread_rwlock_rdlock(&l->lock);
    LiveFission*f=l->fission;
    if(l->poisoned||fstat(l->log_fd,&source_log)||fstat(f->fd,&source_code)||
       (uint64_t)source_log.st_size!=l->end||(uint64_t)source_code.st_size<(uint64_t)f->J*FISSION_CHUNK*FISSION_ENTRY)goto unlock;
    if(f->pending||f->active!=FISSION_NONE){rc=-4;goto unlock;}
    if((source_log.st_dev==bank_log.st_dev&&source_log.st_ino==bank_log.st_ino)||
       (source_code.st_dev==bank_code.st_dev&&source_code.st_ino==bank_code.st_ino))goto unlock;
    uint64_t header_hash=XXH64(&l->header,sizeof(l->header),0),prefix=0,reason=0;
    if(!exists)reason=1;
    else {
        if(old.source_device!=(uint64_t)source_log.st_dev||old.source_inode!=(uint64_t)source_log.st_ino)reason|=2;
        if(old.source_header_hash!=header_hash)reason|=4;
        if(!reason){if(old.journal_end>l->end)goto unlock;prefix=old.journal_end;}
    }
    /* Pending is durable before ANY previously sealed file is changed. */
    pending=openat(dir,"generation.pending",O_WRONLY|O_CREAT|O_EXCL|O_NOFOLLOW,0600);
    if(pending<0||write_all(pending,&generation,sizeof(generation),0)||fsync(pending)||fsync(dir)||generation_test_failure(1))goto unlock;
    if(!prefix&&XXH64_reset(hash,0))goto unlock;
    for(uint64_t off=prefix;off<l->end;){
        size_t n=l->end-off<GENERATION_BUFFER?(size_t)(l->end-off):GENERATION_BUFFER;
        if(read_all(l->log_fd,source,n,off)||write_all(logfd,source,n,off)||XXH64_update(hash,source,n))goto unlock;
        out[6]+=n;off+=n;
    }
    if(ftruncate(logfd,(off_t)l->end)||fsync(logfd)||generation_test_failure(2))goto unlock;
    uint64_t journal_hash=XXH64_digest(hash),code_bytes=(uint64_t)source_code.st_size;
    if(XXH64_reset(hash,0))goto unlock;
    for(uint64_t off=0;off<code_bytes;){
        size_t n=code_bytes-off<GENERATION_BUFFER?(size_t)(code_bytes-off):GENERATION_BUFFER;
        if(read_all(f->fd,source,n,off)||XXH64_update(hash,source,n))goto unlock;
        out[8]+=n;
        size_t oldn=off<(uint64_t)bank_code.st_size?(size_t)(((uint64_t)bank_code.st_size-off)<n?((uint64_t)bank_code.st_size-off):n):0;
        if(oldn&&read_all(codefd,prior,oldn,off))goto unlock;
        out[9]+=oldn;
        if(oldn!=n||memcmp(source,prior,n)){
            if(write_all(codefd,source,n,off))goto unlock;
            out[10]+=n;
        }
        off+=n;
    }
    if(ftruncate(codefd,(off_t)code_bytes)||fsync(codefd)||generation_test_failure(3))goto unlock;
    uint64_t code_hash=XXH64_digest(hash),state_bytes=0,state_hash=0;
    if(generation_write_state(l,dir,logfd,codefd,&state_bytes,&state_hash))goto unlock;
    uint64_t cfg[5]={FISSION_MAGIC,1,f->cap,f->maximum,0};cfg[4]=XXH64(cfg,32,0);
    int cfd=openat(dir,"fission.config",O_WRONLY|O_CREAT|O_TRUNC|O_NOFOLLOW,0600);
    if(cfd<0)goto unlock;
    int config_bad=write_all(cfd,cfg,sizeof(cfg),0)||fsync(cfd);close(cfd);if(config_bad)goto unlock;
    if(generation_base_tags(l,dir,out+12)||generation_test_failure(4))goto unlock;
    seal=(FissionGenerationSeal){GENERATION_MAGIC,1,generation,source_log.st_dev,source_log.st_ino,header_hash,
        l->end,journal_hash,code_bytes,code_hash,bank_log.st_dev,bank_log.st_ino,bank_code.st_dev,bank_code.st_ino,
        l->base_tags?l->base_tags->header.header_hash:0,l->base_n+l->count,
        roaring_bitmap_get_cardinality(l->deleted),l->request_count,f->K,f->J,f->records,f->splits,state_bytes,state_hash,0};
    seal.checksum=XXH64(&seal,offsetof(FissionGenerationSeal,checksum),0);
    seal_fd=openat(dir,".generation.seal.tmp",O_WRONLY|O_CREAT|O_EXCL|O_NOFOLLOW,0600);
    if(seal_fd<0||write_all(seal_fd,&seal,sizeof(seal),0)||fsync(seal_fd)||fsync(dir)||generation_test_failure(5)||
       renameat(dir,".generation.seal.tmp",dir,"generation.seal")||fsync(dir)||generation_test_failure(6)||
       unlinkat(dir,"generation.pending",0)||fsync(dir))goto unlock;
    out[0]=generation;out[1]=seal.count;out[2]=l->end;out[3]=seal.deleted_count;out[4]=l->request_count;
    out[5]=prefix;out[11]=state_bytes;out[15]=f->K;out[16]=f->records;out[17]=reason;
    out[18]=code_bytes;out[19]=f->J;out[20]=journal_hash;out[21]=code_hash;out[22]=state_hash;out[23]=sizeof(seal);
    rc=0;
unlock:
    pthread_rwlock_unlock(&l->lock);live_fission_maintenance_unlock(l);
    out[14]=generation_now()-locked;pthread_mutex_unlock(&l->writer_mutex);
done:
    out[13]=generation_now()-began;
    if(seal_fd>=0)close(seal_fd);if(pending>=0)close(pending);
    if(codefd>=0)close(codefd);if(logfd>=0)close(logfd);if(banklock>=0)close(banklock);if(dir>=0)close(dir);
    free(source);free(prior);if(hash)XXH64_freeState(hash);return rc;
}
int anchor_live_experimental_generation_stats(AnchorLive*l,uint64_t out[12]){
    if(!l||!out||anchor_live_read_lock(l))return -1;
    uint64_t v[]={l->generation_readonly,l->generation.generation,l->generation_prepared_loads,
        l->generation_fission_replays,l->generation_fission_rebuilds,l->generation_logical_records,
        l->generation_logical_bytes,l->generation_logical_ns,l->base_n+l->count,l->end,
        roaring_bitmap_get_cardinality(l->deleted),l->request_count};
    memcpy(out,v,sizeof(v));anchor_live_read_unlock(l);return 0;
}
