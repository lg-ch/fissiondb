/* Experimental, local rotating-bank publication. Not a network protocol. */
#ifdef FISSIONDB_TEST_GENERATION_FAILURES
#include <signal.h>
#endif
#define GENERATION_MAGIC UINT64_C(0x314e454746534946)
#define GENERATION_BUFFER (1024u*1024u)
typedef struct {
    uint64_t magic,version,generation;
    uint64_t source_device,source_inode,source_header_hash;
    uint64_t journal_end,journal_hash,code_bytes,code_hash;
    uint64_t log_device,log_inode,code_device,code_inode;
    uint64_t base_tag_header_hash,count,deleted_count,request_count;
    uint64_t cells,chunks,records,splits,state_bytes,state_hash;
    uint64_t checksum;
} FissionGenerationSeal;
static uint64_t generation_now(void){
    struct timespec t;clock_gettime(CLOCK_MONOTONIC,&t);
    return (uint64_t)t.tv_sec*UINT64_C(1000000000)+(uint64_t)t.tv_nsec;
}
