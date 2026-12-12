"""Container conversion is independent of routing and vector fixture size."""
from pathlib import Path
import ctypes as C
import ctypes.util
from concurrent.futures import ThreadPoolExecutor
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_roaring_bulk_export_boundaries_shared_and_canaries(tmp_path):
    source = tmp_path / 'export.c'
    source.write_text(r'''
#include <assert.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <roaring/roaring.h>
#include "experiments/frozen_filter_mask/bitmap.inc"
int main(void){
    roaring_bitmap_t*r=roaring_bitmap_create();assert(r);
    const uint32_t sparse[]={0,1,62,63,64,65,65534,65535,262144,UINT32_MAX};
    roaring_bitmap_add_many(r,sizeof(sparse)/sizeof(*sparse),sparse);
    for(uint32_t i=65536;i<131072;i+=2)roaring_bitmap_add(r,i);
    roaring_bitmap_add_range(r,131072,196608);
    roaring_bitmap_add_range(r,196669,196745);
    roaring_bitmap_add_range(r,200000,230001);
    roaring_bitmap_run_optimize(r);
    roaring_bitmap_set_copy_on_write(r,true);
    roaring_bitmap_t*shared=roaring_bitmap_copy(r);assert(shared);
    int seen[5]={0},shared_count=0;
    for(int i=0;i<shared->high_low_container.size;i++){
        uint8_t t=shared->high_low_container.typecodes[i];
        shared_count+=t==SHARED_CONTAINER_TYPE_CODE;
        container_unwrap_shared(shared->high_low_container.containers[i],&t);seen[t]++;
    }
    assert(shared_count&&seen[ARRAY_CONTAINER_TYPE_CODE]&&seen[BITSET_CONTAINER_TYPE_CODE]&&seen[RUN_CONTAINER_TYPE_CODE]);
    const uint64_t limits[]={0,1,63,64,65,65535,65536,65537,131071,131072,131073,196608,196669,196670,196744,196745,230000,230001,262145};
    for(unsigned mode=0;mode<2;mode++)for(unsigned z=0;z<sizeof(limits)/sizeof(*limits);z++){
        const roaring_bitmap_t*b=mode?shared:r;uint64_t n=limits[z],words=(n+63)/64;
        uint64_t*raw=malloc((size_t)(words+2)*8),*want=calloc((size_t)(words?words:1),8);assert(raw&&want);
        memset(raw,0x55,(size_t)(words+2)*8);raw[0]=raw[words+1]=UINT64_C(0xdeadbeef12345678);
        uint64_t count=0,containers=0;
        roaring_uint32_iterator_t it;roaring_init_iterator(b,&it);
        while(it.has_value&&(uint64_t)it.current_value<n){uint32_t id=it.current_value;want[id>>6]|=UINT64_C(1)<<(id&63);count++;roaring_advance_uint32_iterator(&it);}
        assert(frozen_filter_export(raw+1,n,b,&containers)==count);
        assert(!memcmp(raw+1,want,(size_t)words*8));
        assert(raw[0]==UINT64_C(0xdeadbeef12345678)&&raw[words+1]==raw[0]);
        if(n==0)assert(containers==0);
        free(want);free(raw);
    }
    roaring_bitmap_free(shared);roaring_bitmap_free(r);return 0;
}
''')
    binary = tmp_path / 'export'
    subprocess.run(['cc', '-O2', '-std=c11', '-Wall', '-Wextra', '-Werror',
                    '-Wno-misleading-indentation', '-I', str(ROOT), str(source),
                    '-lroaring', '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True, timeout=30)


@pytest.fixture(scope='module')
def filter_live_lib(tmp_path_factory):
    root = tmp_path_factory.mktemp('filter-groups-native')
    wrapper = root / 'alloc.c'
    wrapper.write_text('''
#include <stddef.h>
void *__real_malloc(size_t);
static int fail_once;
void test_fail_dedup_once(void){fail_once=1;}
void *__wrap_malloc(size_t size){
    if(fail_once&&size==3*sizeof(void*)){fail_once=0;return NULL;}
    return __real_malloc(size);
}
''')
    path = root / 'live.so'
    subprocess.run(['cc', '-O2', '-fPIC', '-shared', '-std=c11', '-fopenmp', '-Wall', '-Wextra',
                    '-Werror', '-Wno-unused-parameter', '-Wno-misleading-indentation',
                    str(ROOT/'src/anchor_live.c'), str(wrapper), '-Wl,--wrap=malloc',
                    '-lm', '-luring', '-lroaring', '-lxxhash', '-lpthread', '-lcurl',
                    '-o', str(path)], check=True)
    lib = C.CDLL(str(path))
    void = C.c_void_p
    signatures = {
        'anchor_live_open': ([C.c_char_p, C.c_uint64, C.c_uint64, C.c_int, C.c_int, C.c_int], void),
        'anchor_live_close': ([void], None),
        'anchor_live_read_lock': ([void], C.c_int),
        'anchor_live_read_unlock': ([void], None),
        'anchor_live_set_tags': ([void, C.c_uint32, C.POINTER(C.c_char_p), C.c_int], C.c_int),
        'anchor_live_delete': ([void, C.c_uint32], C.c_int),
        'anchor_live_filter_profiled': ([void, C.POINTER(C.c_char_p), C.POINTER(C.c_int), C.c_int, void], void),
        'anchor_live_exclude_deleted': ([void, void], None),
        'test_fail_dedup_once': ([], None),
    }
    for name, (args, returns) in signatures.items():
        fn = getattr(lib, name); fn.argtypes = args; fn.restype = returns
    return lib


@pytest.mark.parametrize('allocation_failure', [False, True])
def test_alias_groups_metadata_replacement_and_fallback(filter_live_lib, tmp_path, allocation_failure):
    from test_fission_base_tags_delivery import write_base_tags
    lib = filter_live_lib
    live = tmp_path/'live'
    def opened():
        handle = lib.anchor_live_open(str(live).encode(), 12345, 70, 8, 2, 1)
        assert handle
        return handle
    handle = opened(); lib.anchor_live_close(handle)
    write_base_tags(live/'base-tags.bin', {'category=a': range(70), 'category=b': range(70),
                    'category=c': range(32, 70)}, 70, 12345)
    roaring = C.CDLL(ctypes.util.find_library('roaring'))
    roaring.roaring_bitmap_get_cardinality.argtypes = [C.c_void_p]
    roaring.roaring_bitmap_get_cardinality.restype = C.c_uint64
    roaring.roaring_bitmap_to_uint32_array.argtypes = [C.c_void_p, C.POINTER(C.c_uint32)]
    roaring.roaring_bitmap_free.argtypes = [C.c_void_p]
    def query(handle, groups):
        keys = [key.encode() for group in groups for key in group]
        raw_keys = (C.c_char_p*len(keys))(*keys)
        raw_groups = (C.c_int*len(groups))(*map(len, groups))
        profile = (C.c_uint64*20)()
        assert lib.anchor_live_read_lock(handle) == 0
        try:
            bitmap = lib.anchor_live_filter_profiled(handle, raw_keys, raw_groups, len(groups), profile)
            assert bitmap
            lib.anchor_live_exclude_deleted(handle, bitmap)
            count = roaring.roaring_bitmap_get_cardinality(bitmap)
            ids = (C.c_uint32*count)(); roaring.roaring_bitmap_to_uint32_array(bitmap, ids)
            roaring.roaring_bitmap_free(bitmap)
            return list(ids), list(profile)
        finally:
            lib.anchor_live_read_unlock(handle)
    handle = opened()
    try:
        if allocation_failure: lib.test_fail_dedup_once()
        ids, stats = query(handle, [['category=a', 'category=b', 'category=a'], ['category=b']])
        assert ids == list(range(70))
        assert stats[2] == 4
        assert stats[3] == (4 if allocation_failure else 2)
        assert stats[12] == (0 if allocation_failure else 2)
        assert stats[14] == int(allocation_failure)
        assert stats[13] == (0 if allocation_failure else 3*C.sizeof(C.c_void_p))
        assert stats[4] > 0 and stats[1] > 0 and stats[5] > 0 and stats[7] > 0
        # Metadata-only base replacement is removed from old immutable tags,
        # then reintroduced only into its new current group, including aliases.
        keys = (C.c_char_p*1)(b'category=c')
        assert lib.anchor_live_set_tags(handle, 0, keys, 1) == 0
        assert lib.anchor_live_delete(handle, 69) == 0
        assert query(handle, [['category=a', 'category=b'], ['category=b']])[0] == list(range(1, 69))
        assert query(handle, [['category=a', 'category=c'], ['category=c']])[0] == [0]+list(range(32, 69))
        assert query(handle, [['category=missing']])[0] == []
        assert query(handle, [[], ['category=a']])[0] == []
    finally:
        lib.anchor_live_close(handle)
    handle = opened()
    try:
        assert query(handle, [['category=a', 'category=c'], ['category=c']])[0] == [0]+list(range(32, 69))
        def concurrent(i):
            groups = [['category=a', 'category=b', 'category=a'], ['category=b']] if i%2 else [['category=c']]
            ids, profile = query(handle, groups)
            expected = list(range(1, 69)) if i%2 else [0]+list(range(32, 69))
            assert ids == expected
            assert profile[2:4] == ([4, 2] if i%2 else [1, 1])
            assert profile[12] == (2 if i%2 else 0)
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(concurrent, range(32)))
    finally:
        lib.anchor_live_close(handle)
