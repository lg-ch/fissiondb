"""Pure selection tests: bonus candidates cannot enlarge the suffix-page set.

The tiny C harness supplies only the structs/helper dependencies used by bonus.inc;
no engine files, dataset, io_uring or benchmark process is opened.
"""
import ctypes as C
from pathlib import Path
import subprocess

import numpy as np
import pytest

HERE = Path(__file__).resolve().parent
HARNESS = r'''
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <limits.h>
typedef struct {uint64_t K,suffix_bytes;} RcMeta;
typedef struct {uint64_t prefix,suffix,checksum;uint32_t count,reserved;} RcCell;
typedef struct {uint16_t beta,gain;uint8_t code[32];} RcPrefix;
typedef struct {uint64_t offset;uint32_t id;uint8_t code[32];uint32_t reserved;} RcSecondary;
typedef struct {RcPrefix p;uint32_t position,route;float score;} RcCandidate;
typedef struct {uint32_t id;uint64_t offset;float score;} PgCandidate;
typedef struct {RcMeta m;RcCell*cells;} RcIndex;
_Static_assert(sizeof(RcSecondary)==48&&sizeof(RcCandidate)==48,"256-bit test layout");
static uint64_t mix(uint64_t x){x^=x>>30;x*=UINT64_C(0xbf58476d1ce4e5b9);x^=x>>27;x*=UINT64_C(0x94d049bb133111eb);return x^(x>>31);}
static int rc_visit_cmp(const void*a,const void*b){const RcCandidate*x=a,*y=b;return x->route==y->route?(x->position>y->position)-(x->position<y->position):(x->route>y->route)-(x->route<y->route);}
#include "BONUS_PATH"
int test_bonus(const uint64_t*primary,uint32_t pn,const uint64_t*reservoir,uint32_t rn,
               uint64_t*out,float*markers,uint32_t cap){
    RcCell cells[2]={{0,0,0,256,0},{0,12288,0,256,0}};
    RcIndex x={{2,24576},cells};PgCandidate routes[2]={{1,0,0},{0,0,0}};
    RcCandidate*p=calloc(pn?pn:1,sizeof(*p)),*r=calloc(rn?rn:1,sizeof(*r)),*o=calloc(cap?cap:1,sizeof(*o));
    if(!p||!r||!o){free(p);free(r);free(o);return -99;}
    for(uint32_t i=0;i<pn;i++){p[i].route=primary[i]>>32;p[i].position=(uint32_t)primary[i];p[i].score=1000+i;}
    for(uint32_t i=0;i<rn;i++){r[i].route=reservoir[i]>>32;r[i].position=(uint32_t)reservoir[i];r[i].score=2000+i;}
    int n=rc_add_page_bonus(&x,routes,2,p,pn,r,rn,o,cap);
    if(n>=0)for(int i=0;i<n;i++){out[i]=((uint64_t)o[i].route<<32)|o[i].position;markers[i]=o[i].score;}
    free(p);free(r);free(o);return n;
}
'''


@pytest.fixture(scope='module')
def helper(tmp_path_factory):
    p=tmp_path_factory.mktemp('cascade-bonus-helper')
    source=p/'test.c'; library=p/'test.so'
    source.write_text(HARNESS.replace('BONUS_PATH',str(HERE/'bonus.inc')))
    subprocess.run(['cc','-std=c11','-O2','-Wall','-Wextra','-Werror','-shared','-fPIC',
                    str(source),'-o',str(library)],check=True)
    lib=C.CDLL(str(library))
    lib.test_bonus.argtypes=[C.c_void_p,C.c_uint32,C.c_void_p,C.c_uint32,C.c_void_p,C.c_void_p,C.c_uint32]
    lib.test_bonus.restype=C.c_int
    lib.rc_bonus_scratch_bytes.argtypes=[C.c_uint32,C.c_uint32];lib.rc_bonus_scratch_bytes.restype=C.c_uint64

    def select(primary,reservoir,capacity=None):
        primary=np.asarray(primary,dtype=np.uint64);reservoir=np.asarray(reservoir,dtype=np.uint64)
        if capacity is None:capacity=len(primary)+len(reservoir)
        result=np.zeros(max(capacity,1),np.uint64);markers=np.zeros(max(capacity,1),np.float32)
        n=lib.test_bonus(primary.ctypes.data,len(primary),reservoir.ctypes.data,len(reservoir),
                         result.ctypes.data,markers.ctypes.data,capacity)
        return n,result[:max(n,0)].tolist(),markers[:max(n,0)].tolist()
    return lib,select


def key(route,position):return (route<<32)|position


def pages(identity):
    route,position=identity>>32,identity&0xffffffff
    # Test routes[0] maps to physical cell1; routes[1] maps to cell0.
    at=(1-route)*12288+position*48
    return {at//4096,(at+47)//4096}


def test_cross_page_requires_both_pages(helper):
    _,select=helper
    primary=[key(1,0)]
    reservoir=[key(1,p) for p in (1,84,85,86)]+[key(0,1)]
    n,out,_=select(primary,reservoir)
    assert n==3 and out==[key(1,p) for p in (0,1,84)]
    primary=[key(1,0),key(1,86)]
    n,out,_=select(primary,[key(1,p) for p in (84,85,169,170,171)])
    assert out==[key(1,p) for p in (0,84,85,86,169)]
    assert set.union(*(pages(p) for p in out))=={0,1}


def test_primary_boundary_includes_companion_and_retains_original(helper):
    _,select=helper
    primary=[key(1,85),key(1,85),key(0,1)]
    reservoir=[key(1,p) for p in (0,85,86,169,170)]+[key(0,1),key(0,1),key(0,84)]
    n,out,markers=select(primary,reservoir)
    assert out==[key(0,p) for p in (1,84)]+[key(1,p) for p in (0,85,86,169)]
    assert markers[out.index(key(1,85))]==1000
    assert markers[out.index(key(0,1))]==1002
    assert set.union(*(pages(p) for p in out))==set.union(*(pages(p) for p in primary))


def test_matches_page_set_reference_and_deduplicates(helper):
    _,select=helper;rng=np.random.default_rng(775)
    all_records=[key(route,p) for route in (0,1) for p in range(256)]
    for count in range(1,7):
        primary=list(map(int,rng.choice(all_records,size=count,replace=False)))
        reservoir=list(map(int,rng.permutation(all_records)))+primary
        required=set.union(*(pages(p) for p in primary))
        expected=sorted(set(primary)|{p for p in reservoir if pages(p)<=required})
        n,out,_=select(primary,reservoir)
        assert n==len(expected) and out==expected
        assert set.union(*(pages(p) for p in out))==required


def test_empty_capacity_errors_and_bad_record_bounds(helper):
    lib,select=helper
    assert select([],[])[0]==0
    assert select([],[key(0,1)])[0]==0
    assert select([key(1,0)],[key(1,1)],capacity=1)[0]==-3
    assert select([key(1,0)],[],capacity=0)[0]==-1
    assert select([key(2,0)],[])[0]==-1
    assert select([key(1,256)],[])[0]==-1
    assert select([key(1,0)],[key(2,1)])[0]==-1
    assert lib.rc_bonus_scratch_bytes(8000,32000)==1176576
