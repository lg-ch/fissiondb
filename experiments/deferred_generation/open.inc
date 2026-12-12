static int generation_hash_file(int fd,uint64_t size,XXH64_state_t*hash,uint8_t*buffer){
    if(XXH64_reset(hash,0))return -1;
    for(uint64_t off=0;off<size;){
        size_t n=size-off<GENERATION_BUFFER?(size_t)(size-off):GENERATION_BUFFER;
        if(read_all(fd,buffer,n,off)||XXH64_update(hash,buffer,n))return -1;
        off+=n;
    }
    return 0;
}
static int generation_read_seal(int dir,FissionGenerationSeal*seal){
    struct stat st;
    if(!fstatat(dir,"generation.pending",&st,AT_SYMLINK_NOFOLLOW))return -1;
    if(errno!=ENOENT)return -1;
    int fd=openat(dir,"generation.seal",O_RDONLY|O_NOFOLLOW);
    if(fd<0)return errno==ENOENT?0:-1;
    int bad=fstat(fd,&st)||!S_ISREG(st.st_mode)||st.st_size!=(off_t)sizeof(*seal)||
        read_all(fd,seal,sizeof(*seal),0)||seal->magic!=GENERATION_MAGIC||seal->version!=1||
        !seal->generation||seal->journal_end<sizeof(LiveHeader)||
        seal->checksum!=XXH64(seal,offsetof(FissionGenerationSeal,checksum),0);
    close(fd);return bad?-1:1;
}
static int generation_validate_file(int dir,const char*name,uint64_t size,uint64_t checksum,
                                  uint64_t device,uint64_t inode){
    int fd=openat(dir,name,O_RDONLY|O_NOFOLLOW);if(fd<0)return -1;
    uint8_t*buffer=malloc(GENERATION_BUFFER);XXH64_state_t*hash=XXH64_createState();struct stat st;
    int rc=-1;
    if(!buffer||!hash||fstat(fd,&st)||!S_ISREG(st.st_mode)||(uint64_t)st.st_size!=size||
       (device&&(uint64_t)st.st_dev!=device)||(inode&&(uint64_t)st.st_ino!=inode)||
       generation_hash_file(fd,size,hash,buffer)||XXH64_digest(hash)!=checksum)goto done;
    rc=0;
done:free(buffer);if(hash)XXH64_freeState(hash);close(fd);return rc;
}
static int generation_probe(AnchorLive*l){
    int rc=generation_read_seal(l->dir_fd,&l->generation);
    if(rc<=0)return rc;
    FissionGenerationSeal*s=&l->generation;
    uint64_t cfg[5];struct stat config;
    int config_fd=openat(l->dir_fd,"fission.config",O_RDONLY|O_NOFOLLOW);
    if(config_fd<0)return -1;
    int config_bad=fstat(config_fd,&config)||!S_ISREG(config.st_mode)||config.st_size!=(off_t)sizeof(cfg)||
        read_all(config_fd,cfg,sizeof(cfg),0)||cfg[0]!=UINT64_C(0x314e4f4953534946)||cfg[1]!=1||
        cfg[2]<64||cfg[2]>65536||cfg[3]<2||cfg[3]>1000000||cfg[4]!=XXH64(cfg,32,0);
    close(config_fd);if(config_bad)return -1;
    if(generation_validate_file(l->dir_fd,"live.log",s->journal_end,s->journal_hash,s->log_device,s->log_inode)||
       generation_validate_file(l->dir_fd,"fission.codes",s->code_bytes,s->code_hash,s->code_device,s->code_inode)||
       generation_validate_file(l->dir_fd,"fission.state",s->state_bytes,s->state_hash,0,0))return -1;
    l->generation_readonly=1;return 1;
}
