/* Bounded metadata-only construction helpers. No vector or synthetic metadata. */
#define _GNU_SOURCE
#include <stdint.h>
#include <stddef.h>
#include <string.h>
#include <roaring/roaring.h>
#include <roaring/containers/containers.h>
#include "format.h"

static void range_words(uint64_t *words, uint32_t first, uint32_t end) {
    if (first >= end) return;
    uint32_t a=first>>6,z=(end-1)>>6;
    uint64_t lo=UINT64_MAX<<(first&63),hi=UINT64_MAX>>(63-((end-1)&63));
    if(a==z) { words[a]|=lo&hi; return; }
    words[a]|=lo;
    if(z>a+1) memset(words+a+1,255,(size_t)(z-a-1)*8);
    words[z]|=hi;
}
static int words_for(const roaring_array_t *a,int32_t pos,uint64_t words[1024]) {
    memset(words,0,8192);
    uint8_t type=a->typecodes[pos];
    const void *p=container_unwrap_shared(a->containers[pos],&type);
    if(type==BITSET_CONTAINER_TYPE_CODE) memcpy(words,((const bitset_container_t*)p)->array,8192);
    else if(type==ARRAY_CONTAINER_TYPE_CODE) {
        const array_container_t *x=p;
        for(int32_t i=0;i<x->cardinality;i++) words[x->array[i]>>6]|=UINT64_C(1)<<(x->array[i]&63);
    } else if(type==RUN_CONTAINER_TYPE_CODE) {
        const run_container_t *x=p;
        for(int32_t i=0;i<x->n_runs;i++) range_words(words,x->runs[i].value,
          (uint32_t)x->runs[i].value+(uint32_t)x->runs[i].length+1);
    } else return -1;
    return 0;
}
/* Return -2 on any leaf overlap. The partial output is deliberately preserved. */
int ordered_rank_builder_add(uint64_t *data,uint64_t n,unsigned bits,uint64_t rank,const roaring_bitmap_t *leaf) {
    if(!data || !leaf || !n || !bits || bits>32 || !rank || rank>=(UINT64_C(1)<<bits)) return -1;
    if(!roaring_bitmap_is_empty(leaf) && (uint64_t)roaring_bitmap_maximum(leaf)>=n) return -1;
    const roaring_array_t *a=&leaf->high_low_container;
    for(int32_t i=0;i<a->size;i++) {
        uint64_t words[1024]; if(words_for(a,i,words)) return -1;
        uint64_t *block=data+(uint64_t)a->keys[i]*(bits+1)*1024;
        for(unsigned w=0;w<1024;w++) if(block[w]&words[w]) return -2;
        for(unsigned w=0;w<1024;w++) block[w]|=words[w];
        for(unsigned b=0;b<bits;b++) if((rank>>b)&1)
            for(unsigned w=0;w<1024;w++) block[(b+1)*1024+w]|=words[w];
    }
    return 0;
}
static uint64_t less_than(const uint64_t *p,unsigned bits,unsigned w,uint64_t bound) {
    if(!bound) return 0;
    if(bound>=(UINT64_C(1)<<bits)) return p[w];
    uint64_t less=0,equal=p[w];
    for(unsigned b=bits;b-->0;) { uint64_t plane=p[(b+1)*1024+w];
        if((bound>>b)&1) { less|=equal&~plane; equal&=plane; } else equal&=~plane;
    }
    return less;
}
/* Exact structural check and presence equality against the verified root. */
int ordered_rank_builder_check(const uint64_t *data,uint64_t n,unsigned bits,uint64_t d,
                               const roaring_bitmap_t *presence,uint64_t *out_count) {
    if(!data || !presence || !out_count || !n || !bits || bits>32) return -1;
    const roaring_array_t *a=&presence->high_low_container; int32_t pos=0; uint64_t count=0;
    for(uint64_t bi=0;bi<(n+65535)/65536;bi++) {
        uint64_t expected[1024]={0};
        if(pos<a->size && a->keys[pos]==bi) { if(words_for(a,pos,expected)) return -1; pos++; }
        const uint64_t *p=data+bi*(bits+1)*1024;
        for(unsigned w=0;w<1024;w++) {
            uint64_t combined=0; for(unsigned b=0;b<bits;b++) combined|=p[(b+1)*1024+w];
            uint64_t first=bi*65536+(uint64_t)w*64;
            uint64_t valid=first>=n?0:(n-first<64?UINT64_MAX>>(64-(n-first)):UINT64_MAX);
            if(p[w]!=expected[w] || combined!=p[w] || (combined&~valid) || less_than(p,bits,w,d+1)!=p[w]) return -2;
            count+=(uint64_t)__builtin_popcountll(p[w]);
        }
    }
    if(pos!=a->size) return -3;
    *out_count=count; return 0;
}
size_t ordered_rank_builder_header_size(void) { return sizeof(OrderedRankHeader); }
