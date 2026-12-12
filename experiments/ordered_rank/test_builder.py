"""Small actual-posting fixtures; no production corpus access."""
import ctypes as C
import importlib.util
import json
from pathlib import Path
import struct
from types import SimpleNamespace

import numpy as np
import pytest

SPEC=importlib.util.spec_from_file_location('ordered_rank_builder',Path(__file__).with_name('build.py'))
builder=importlib.util.module_from_spec(SPEC); SPEC.loader.exec_module(builder)


def writer(path, values, n, *, mutate=None, overlap=False, out_of_bounds=False):
    native=builder.Native(); lib=native.r
    lib.roaring_bitmap_create.restype=C.c_void_p
    lib.roaring_bitmap_add_many.argtypes=[C.c_void_p,C.c_size_t,C.c_void_p]
    lib.roaring_bitmap_run_optimize.argtypes=[C.c_void_p]; lib.roaring_bitmap_run_optimize.restype=C.c_bool
    lib.roaring_bitmap_portable_size_in_bytes.argtypes=[C.c_void_p];lib.roaring_bitmap_portable_size_in_bytes.restype=C.c_size_t
    lib.roaring_bitmap_portable_serialize.argtypes=[C.c_void_p,C.c_void_p];lib.roaring_bitmap_portable_serialize.restype=C.c_size_t
    postings={}
    for value, ids in values.items():
        for bits in range(0,65,4):
            key=f'#ord:published_at:timestamp:{bits}:{value>>(64-bits):0{bits//4}x}' if bits else '#ord:published_at:timestamp:0:'
            postings.setdefault(key,set()).update(ids)
    if overlap:
        leaves=[key for key in postings if ':64:' in key]
        postings[leaves[-1]].add(next(iter(postings[leaves[0]])))
    if out_of_bounds:
        leaves=[key for key in postings if ':64:' in key]
        postings[leaves[0]].add(n)
    postings['category=*']={0,1}
    if mutate: mutate(postings)
    payloads={}; entries=[]; offset=80+len(postings)*280
    for key, ids in sorted(postings.items()):
        ids=tuple(sorted(ids))
        if ids not in payloads:
            ptr=lib.roaring_bitmap_create()
            try:
                array=np.array(ids,dtype=np.uint32)
                lib.roaring_bitmap_add_many(ptr,len(ids),array.ctypes.data)
                lib.roaring_bitmap_run_optimize(ptr)
                size=lib.roaring_bitmap_portable_size_in_bytes(ptr)
                raw=C.create_string_buffer(size)
                assert lib.roaring_bitmap_portable_serialize(ptr,raw)==size
                payloads[ids]=(offset,raw.raw,native.xxh(raw.raw));offset+=size
            finally:lib.roaring_bitmap_free(ptr)
        off,raw,checksum=payloads[ids]
        entries.append(builder.SOURCE_ENTRY.pack(key.encode(),off,len(raw),checksum))
    index=b''.join(entries)
    header=builder.SOURCE_HEADER.pack(b'FISBTG01',1,n,0x12345678,len(entries),len(index),native.xxh(index),offset-80-len(index),offset,0)
    header=header[:72]+struct.pack('<Q',native.xxh(header[:72]))
    with path.open('wb') as out:
        out.write(header);out.write(index)
        for off,raw,checksum in payloads.values(): assert out.tell()==off;out.write(raw)
    return postings


@pytest.fixture(scope='session')
def helper(tmp_path_factory):
    p=tmp_path_factory.mktemp('ordered-helper')/'builder.so'
    builder.compile_helper(p)
    return p


def options(tmp_path,helper,**kw):
    values=dict(source=str(tmp_path/'base-tags.bin'),output=str(tmp_path/'ordered.bin'),work_dir=str(tmp_path/'build'),
                field='published_at',kind='timestamp',expected_dictionary_count=None,reserve_bytes=0,max_memory_bytes=4_000_000_000,
                max_output_bytes=100_000_000,helper=str(helper),plan_only=False)
    values.update(kw);return SimpleNamespace(**values)


def read_ranks(path):
    raw=path.read_bytes();h=builder.OUTPUT_HEADER.unpack_from(raw)
    u=list(h[1:25]);n=u[2];d=u[7];bits=u[8];blocks=u[10];data_offset=u[16]
    native=builder.Native();zero=bytearray(raw[:512]);struct.pack_into('<Q',zero,8+21*8,0)
    assert native.xxh(bytes(zero))==u[21]
    assert native.xxh(raw[512:512+8*d])==u[19]
    assert native.xxh(raw[u[14]:u[14]+u[15]])==u[20]
    rank=np.zeros(blocks*65536,dtype=np.uint32);presence=np.zeros(blocks*65536,dtype=bool)
    for bi in range(blocks):
        chunk=raw[data_offset+bi*u[11]:data_offset+(bi+1)*u[11]]
        assert native.xxh(chunk)==struct.unpack_from('<Q',raw,u[14]+8*bi)[0]
        packed=np.frombuffer(chunk,dtype=np.uint8).reshape(bits+1,8192)
        planes=np.unpackbits(packed,axis=1,bitorder='little')
        presence[bi*65536:(bi+1)*65536]=planes[0]
        for bit in range(bits):rank[bi*65536:(bi+1)*65536]|=planes[bit+1].astype(np.uint32)<<bit
    assert not np.any(rank[n:]);assert not np.any(presence[n:]);assert np.array_equal(rank>0,presence)
    return rank[:n],u


def test_exact_sparse_dense_run_aliases_and_dictionary_gaps(tmp_path,helper):
    n=2*65536+123
    values={0:list(range(0,30000)),1:list(range(30000,65000,3)),16:list(range(65536,65536+18000,2)),
            2**63-1:[65536+20000,65536+20017,n-1],2**64-1:list(range(100000,105000))}
    source=tmp_path/'base-tags.bin';postings=writer(source,values,n);before=source.read_bytes()
    report=builder.build(options(tmp_path,helper))
    ranks,u=read_ranks(tmp_path/'ordered.bin')
    expected=np.zeros(n,dtype=np.uint32)
    for rank,(value,ids) in enumerate(sorted(values.items()),1):expected[ids]=rank
    assert np.array_equal(ranks,expected)
    assert report['status']=='pass';assert report['present_count']==np.count_nonzero(expected)
    assert report['verification']['prefix_keys_verified']==len(postings)-1
    assert report['verification']['leaf_count']==5
    assert source.read_bytes()==before
    assert not Path(str(tmp_path/'ordered.bin')+'.partial').exists()
    dictionary=np.array(sorted(values),dtype=np.uint64)
    # Arbitrary bounds and disjoint IN remain exact across dictionary gaps.
    for lo,hi in [(0,0),(1,15),(2,2**63),(0,2**64-1),(17,100)]:
        a=np.searchsorted(dictionary,np.uint64(lo),'left')+1
        z=np.searchsorted(dictionary,np.uint64(hi),'right')
        actual=set(np.flatnonzero((ranks>=a)&(ranks<=z)))
        wanted={i for value,ids in values.items() if lo<=value<=hi for i in ids}
        assert actual==wanted
    assert set(np.flatnonzero(np.isin(ranks,[1,5])))==set(values[0]+values[2**64-1])


@pytest.mark.parametrize('bad',['overlap','prefix','presence','missing_prefix','outside','payload_checksum'])
def test_bad_sources_never_publish_and_preserve_evidence(tmp_path,helper,bad):
    values={0:[0,1,2],16:[4,7],2**63:[9,11]};n=123
    def mutate(postings):
        if bad=='prefix':postings['#ord:published_at:timestamp:4:0'].discard(0)
        if bad=='presence':postings['#ord:published_at:timestamp:0:'].add(15)
        if bad=='missing_prefix':del postings['#ord:published_at:timestamp:8:00']
    path=tmp_path/'base-tags.bin'
    writer(path,values,n,mutate=mutate,overlap=bad=='overlap',out_of_bounds=bad=='outside')
    if bad=='payload_checksum':
        data=bytearray(path.read_bytes())
        _,off,size,_=builder.SOURCE_ENTRY.unpack_from(data,80)
        data[off+size-1]^=1;path.write_bytes(data)
    with pytest.raises(ValueError):builder.build(options(tmp_path,helper))
    assert not (tmp_path/'ordered.bin').exists()
    failure=json.loads((tmp_path/'build/failure.json').read_text());assert failure['status']=='failed'
    if bad!='missing_prefix':assert Path(str(tmp_path/'ordered.bin')+'.partial').exists()


def test_budget_and_existing_outputs_refused(tmp_path,helper):
    writer(tmp_path/'base-tags.bin',{123:[0,4],456:[1,6]},7)
    output=tmp_path/'ordered.bin';output.write_bytes(b'preserve')
    with pytest.raises(FileExistsError):builder.build(options(tmp_path,helper))
    assert output.read_bytes()==b'preserve'
    with pytest.raises(ValueError,match='budget'):
        builder.build(options(tmp_path,helper,work_dir=str(tmp_path/'budget'),max_output_bytes=1))
    assert output.read_bytes()==b'preserve'


def test_one_rank_presence_and_tail(tmp_path,helper):
    writer(tmp_path/'base-tags.bin',{2**64-1:[0,63,64,65535,65536]},65537)
    report=builder.build(options(tmp_path,helper));ranks,u=read_ranks(tmp_path/'ordered.bin')
    assert u[8]==1;assert set(np.flatnonzero(ranks))=={0,63,64,65535,65536}
    assert report['verification']['source_checksums_verified']==1


def test_source_identity_change_prevents_publication(tmp_path,helper,monkeypatch):
    import os
    path=tmp_path/'base-tags.bin';writer(path,{1:[0,1],2:[3,7]},123)
    old=os.pread;changed=False
    def modifying_pread(fd,count,offset):
        nonlocal changed
        raw=old(fd,count,offset)
        if offset>80 and not changed:
            changed=True
            st=path.stat();os.utime(path,ns=(st.st_atime_ns,st.st_mtime_ns+1000000))
        return raw
    monkeypatch.setattr(os,'pread',modifying_pread)
    with pytest.raises(ValueError,match='identity changed'):
        builder.build(options(tmp_path,helper))
    assert changed
    assert not (tmp_path/'ordered.bin').exists()
    assert (tmp_path/'ordered.bin.partial').exists()
