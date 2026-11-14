"""Small deterministic scheduling/assembly tests; no corpus IO or benchmark."""
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent

HARNESS = r'''
#include <assert.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <stdio.h>
#include <xxhash.h>
#define RC_WIDTH 64u
#define RC_BUFFER (8u*1024u*1024u)
#ifndef RC_BITS
#define RC_BITS 256u
#endif
#define RC_SUFFIX_CODE (64u-RC_BITS/8u)
typedef struct {uint64_t offset;uint32_t id;uint8_t code[RC_SUFFIX_CODE];uint32_t reserved;} RcSecondary;
typedef struct {uint64_t suffix;} RcCell;
typedef struct {uint32_t id;} PgCandidate;
typedef struct {uint32_t position,route;} RcCandidate;
typedef struct {uint64_t page;uint32_t candidate,part;} RcNeed;
typedef struct {uint32_t count,pending,route[RC_WIDTH];uint64_t offset[RC_WIDTH];uint32_t length[RC_WIDTH];uint8_t*data[RC_WIDTH];} RcBatch;
typedef struct {struct {uint64_t suffix_bytes;}m;RcCell*cells;uint8_t*io[2];uint64_t*checksums;int suffix;} RcIndex;
typedef struct {double read_ms,score_ms;uint64_t stage2_reads,stage2_bytes;} RcStats;
static uint8_t*disk;static uint32_t pending,submitted,aborted;static uint64_t submitted_bytes;
static double now_ms(void){return 0;}
static int rc_abort(RcIndex*x){(void)x;pending=0;aborted++;return -1;}
static int rc_submit(RcIndex*x,RcBatch*b,int fd){
 (void)x;(void)fd;assert(!pending);assert(!b->pending);pending=b->pending=b->count;
 for(uint32_t i=0;i<b->count;i++){assert(b->offset[i]%4096==0&&b->length[i]%4096==0);assert((uintptr_t)b->data[i]%4096==0);submitted++;submitted_bytes+=b->length[i];}
 return 0;
}
static int rc_wait(RcIndex*x,RcBatch*b,int tail){
 (void)tail;assert(pending==b->count);
 for(uint32_t i=0;i<b->count;i++){assert(b->offset[i]+b->length[i]<=x->m.suffix_bytes);memcpy(b->data[i],disk+b->offset[i],b->length[i]);}
 pending=b->pending=0;return 0;
}
#include "IO_INCLUDE"
static int compare_need(const void*a,const void*b){uint64_t x=((const RcNeed*)a)->page,y=((const RcNeed*)b)->page;return (x>y)-(x<y);}
static void init(RcIndex*x,uint32_t pages){
 memset(x,0,sizeof(*x));x->m.suffix_bytes=(uint64_t)pages*4096;x->cells=calloc(1,sizeof(*x->cells));
 x->checksums=malloc(pages*8);disk=malloc(x->m.suffix_bytes);
 assert(!posix_memalign((void**)&x->io[0],4096,RC_BUFFER));assert(!posix_memalign((void**)&x->io[1],4096,RC_BUFFER));
 for(uint64_t j=0;j<x->m.suffix_bytes;j++)disk[j]=(uint8_t)(j*31+j/256);
 for(uint32_t j=0;j<pages;j++)x->checksums[j]=XXH64(disk+(uint64_t)j*4096,4096,j);
 pending=submitted=aborted=0;submitted_bytes=0;
}
static void destroy(RcIndex*x){free(x->io[0]);free(x->io[1]);free(x->cells);free(x->checksums);free(disk);}
static void planner(void){
 RcIndex x;init(&x,1000);RcNeed n[]={{1,0,0},{1,1,0},{2,2,0},{4,3,0},{4,4,0},{7,5,0},{8,6,0},{9,7,0}};RcSuffixBatch b={0};uint32_t next=0;
 assert(!rc_suffix_prepare(&x,n,8,&next,&b,0,32,0));assert(next==8&&b.io.count==3);
 assert(b.io.offset[0]==4096&&b.io.length[0]==8192&&b.starts[0]==0&&b.ends[0]==3);
 assert(b.io.offset[1]==4*4096&&b.io.length[1]==4096&&b.starts[1]==3&&b.ends[1]==5);
 assert(b.io.offset[2]==7*4096&&b.io.length[2]==3*4096);
 next=0;assert(!rc_suffix_prepare(&x,n,8,&next,&b,1,1,0));assert(next==8&&b.io.count==6);
 next=0;assert(!rc_suffix_prepare(&x,n,8,&next,&b,0,32,1));assert(next==8&&b.io.count==2&&b.io.length[0]==4*4096);
 next=0;assert(!rc_suffix_prepare(&x,n,8,&next,&b,0,32,2));assert(next==8&&b.io.count==1&&b.io.length[0]==9*4096);
 RcNeed many[70];for(uint32_t i=0;i<70;i++)many[i]=(RcNeed){2*i,i,0};next=0;
 assert(!rc_suffix_prepare(&x,many,70,&next,&b,0,32,0));assert(next==64&&b.io.count==64);
 assert(!rc_suffix_prepare(&x,many,70,&next,&b,1,32,0));assert(next==70&&b.io.count==6);
 next=0;assert(rc_suffix_prepare(&x,n,8,&next,&b,0,0,0)<0);
 n[0].page=1000;assert(rc_suffix_prepare(&x,n,8,&next,&b,0,32,0)<0);
 destroy(&x);
}
static void assembly(int overlap,int sparse,int corrupt){
 RcIndex x;init(&x,512);enum{N=200};PgCandidate routes[]={{0}};RcCandidate hits[N];RcSecondary tails[N];RcNeed needs[N*2];uint32_t nn=0;
 memset(tails,0,sizeof(tails));
 for(uint32_t i=0;i<N;i++){
  uint32_t position=sparse?(i*2*4096/sizeof(RcSecondary)):i;hits[i]=(RcCandidate){position,0};uint64_t at=(uint64_t)position*sizeof(RcSecondary);
  needs[nn++]=(RcNeed){at/4096,i,0};if(at%4096+sizeof(RcSecondary)>4096)needs[nn++]=(RcNeed){at/4096+1,i,1};
 }
 qsort(needs,nn,sizeof(*needs),compare_need);
 uint64_t unique=0,previous=UINT64_MAX;for(uint32_t i=0;i<nn;i++)if(needs[i].page!=previous){unique++;previous=needs[i].page;}
 if(corrupt)disk[0]^=1;
 RcStats st={0};int rc=rc_fetch_suffix_optimized(&x,routes,hits,tails,needs,nn,&st,32,0,overlap);
 if(corrupt){assert(rc==-5);assert(!pending);if(overlap&&sparse)assert(aborted==1);}
 else{
  assert(!rc&&!pending);assert(st.stage2_bytes==unique*4096&&submitted_bytes==st.stage2_bytes);assert(st.stage2_reads==submitted);
  if(!sparse)assert(st.stage2_reads==1);else assert(st.stage2_reads<=unique);
  for(uint32_t i=0;i<N;i++)assert(!memcmp(tails+i,disk+(uint64_t)hits[i].position*sizeof(RcSecondary),sizeof(RcSecondary)));
 }
 destroy(&x);
}
int main(void){planner();for(int overlap=0;overlap<2;overlap++)for(int sparse=0;sparse<2;sparse++)for(int corrupt=0;corrupt<2;corrupt++)assembly(overlap,sparse,corrupt);puts("planner, assembly, checksums and pending cleanup OK");}
'''


@pytest.mark.parametrize('bits', [128, 256])
def test_suffix_scheduler_preserves_bytes_and_secondary_records(tmp_path, bits):
    source = tmp_path / 'test.c'
    source.write_text(HARNESS.replace('IO_INCLUDE', str(HERE / 'io_optimized.inc')))
    binary = tmp_path / 'test'
    subprocess.run(['cc', '-O1', '-Wall', '-Wextra', '-Werror', '-std=gnu11',
                    f'-DRC_BITS={bits}', str(source), '-lxxhash', '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True, capture_output=True, text=True)
