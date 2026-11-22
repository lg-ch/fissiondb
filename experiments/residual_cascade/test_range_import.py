"""Bounded lossless range-import dictionary without vector/index construction."""
import ctypes as C
from pathlib import Path
import platform
import subprocess

import pytest

HERE = Path(__file__).resolve().parent


@pytest.fixture(scope='module')
def helper(tmp_path_factory):
    directory = tmp_path_factory.mktemp('range-import-helpers')
    wrapper = directory / 'range-import.c'
    wrapper.write_text('#include "' + str(HERE / 'static_cascade.c') + '"\n' + r'''
void *test_import_open(const char *out,uint64_t n,int *active){
    ScRangeImport*p=calloc(1,sizeof(*p));if(!p){*active=-1;return NULL;}
    p->fd=-1;p->codes=MAP_FAILED;*active=sr_import_begin(p,out,n);
    if(*active!=1){sr_import_clear(p);free(p);return NULL;}return p;
}
void test_import_close(void*ptr){ScRangeImport*p=ptr;if(p){sr_import_clear(p);free(p);}}
int test_import_ordinal(void*ptr,uint64_t key,uint16_t*out){return sr_import_ordinal(ptr,key,out);}
uint32_t test_import_count(void*ptr){return ((ScRangeImport*)ptr)->count;}
uint64_t test_import_key(void*ptr,uint32_t ordinal){return ((ScRangeImport*)ptr)->dict[ordinal];}
int test_import_write(void*ptr,uint64_t row,uint16_t code){
    ScRangeImport*p=ptr;if(row>=p->bytes/sizeof(uint16_t))return -1;p->codes[row]=code;return 0;
}
uint16_t test_import_read(void*ptr,uint64_t row){return ((ScRangeImport*)ptr)->codes[row];}
int test_import_file(void*ptr,uint64_t*out){
    ScRangeImport*p=ptr;struct stat st;if(fstat(p->fd,&st))return -1;
    out[0]=st.st_size;out[1]=st.st_nlink;return 0;
}
''')
    flags = ['-march=armv8.2-a+dotprod+fp16'] if platform.machine() == 'aarch64' else ['-march=x86-64']
    path = directory / 'import.so'
    subprocess.run(['cc', '-O2', *flags, '-DRC_BITS=256', '-std=c11', '-fopenmp',
        '-shared', '-fPIC', str(wrapper), str(HERE.parent / 'page_graph/readonly_live.c'),
        '-o', str(path), '-lm', '-fopenmp', '-luring', '-lroaring', '-lxxhash', '-lpthread', '-lcurl'], check=True)
    lib = C.CDLL(str(path))
    lib.test_import_open.argtypes = [C.c_char_p, C.c_uint64, C.POINTER(C.c_int)]
    lib.test_import_open.restype = C.c_void_p
    lib.test_import_close.argtypes = [C.c_void_p]
    lib.test_import_ordinal.argtypes = [C.c_void_p, C.c_uint64, C.POINTER(C.c_uint16)]
    lib.test_import_ordinal.restype = C.c_int
    lib.test_import_count.argtypes = [C.c_void_p]; lib.test_import_count.restype = C.c_uint32
    lib.test_import_key.argtypes = [C.c_void_p, C.c_uint32]; lib.test_import_key.restype = C.c_uint64
    lib.test_import_write.argtypes = [C.c_void_p, C.c_uint64, C.c_uint16]; lib.test_import_write.restype = C.c_int
    lib.test_import_read.argtypes = [C.c_void_p, C.c_uint64]; lib.test_import_read.restype = C.c_uint16
    lib.test_import_file.argtypes = [C.c_void_p, C.POINTER(C.c_uint64)]; lib.test_import_file.restype = C.c_int
    return lib


def test_lossless_dictionary_boundary_and_fallback(helper, tmp_path, monkeypatch):
    monkeypatch.delenv('FISSIONDB_RANGE_RAW_BUILD', raising=False)
    active = C.c_int()
    handle = helper.test_import_open(str(tmp_path / 'unused.range').encode(), 65540, C.byref(active))
    assert active.value == 1 and handle
    try:
        info = (C.c_uint64 * 2)()
        assert helper.test_import_file(handle, info) == 0
        assert list(info) == [65540 * 2, 0]  # bounded tempfile already unlinked
        keys = [(i * 0x9e3779b97f4a7c15) & (2**64 - 1) for i in range(65535)]
        for ordinal, key in enumerate(keys):
            code = C.c_uint16(65535)
            assert helper.test_import_ordinal(handle, key, C.byref(code)) == 0
            assert code.value == ordinal
            assert helper.test_import_write(handle, ordinal, code.value) == 0
            assert helper.test_import_key(handle, code.value) == key
        assert helper.test_import_count(handle) == 65535
        # Once full, duplicates are still representable; only a new key causes
        # the caller to fall back to the original exact raw-scalar build.
        for ordinal in (0, 1, 32768, 65534):
            code = C.c_uint16(65535)
            assert helper.test_import_ordinal(handle, keys[ordinal], C.byref(code)) == 0
            assert code.value == ordinal == helper.test_import_read(handle, ordinal)
        extra = (65535 * 0x9e3779b97f4a7c15) & (2**64 - 1)
        code = C.c_uint16(65535)
        assert helper.test_import_ordinal(handle, extra, C.byref(code)) == 1
        assert helper.test_import_count(handle) == 65535
    finally:
        helper.test_import_close(handle)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize('forced,rows', [(True, 16), (False, (256 * 1024 * 1024) // 2 + 1),
                                       (False, 2**64 - 1)])
def test_raw_forcing_or_large_n_falls_back_without_large_allocation(helper, tmp_path, monkeypatch, forced, rows):
    if forced: monkeypatch.setenv('FISSIONDB_RANGE_RAW_BUILD', '1')
    else: monkeypatch.delenv('FISSIONDB_RANGE_RAW_BUILD', raising=False)
    active = C.c_int()
    handle = helper.test_import_open(str(tmp_path / 'never.range').encode(), rows, C.byref(active))
    try:
        assert active.value == 0 and not handle
    finally:
        if handle: helper.test_import_close(handle)
    assert list(tmp_path.iterdir()) == []
