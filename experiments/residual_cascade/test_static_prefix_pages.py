"""Immutable prefix-page digests and exact page selection on tiny fixtures."""
import ctypes as C
import importlib.util
import os
from pathlib import Path
import platform
import shutil
import struct
import subprocess

import numpy as np
import pytest

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location('prefix_page_fixture', HERE / 'test_static_cascade.py')
BASE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BASE)
source, built = BASE.source, BASE.built


def bind(lib):
    lib.sc_prefix_pages_build.argtypes = [C.c_void_p, C.c_char_p]
    lib.sc_prefix_pages_build.restype = C.c_int
    lib.sc_prefix_pages_open.argtypes = [C.c_void_p, C.c_char_p]
    lib.sc_prefix_pages_open.restype = C.c_void_p
    lib.sc_prefix_pages_close.argtypes = [C.c_void_p]
    lib.sc_prefix_pages_close.restype = None
    lib.sc_prefix_pages_info.argtypes = [C.c_void_p, C.POINTER(C.c_uint64)]
    lib.sc_prefix_pages_info.restype = C.c_int
    lib.test_scpp_mask_pages.argtypes = [C.c_void_p, C.c_uint32, C.c_void_p, C.c_uint32]
    lib.test_scpp_mask_pages.restype = C.c_int
    lib.test_scpp_verify_page.argtypes = [C.c_void_p, C.c_uint64, C.c_void_p]
    lib.test_scpp_verify_page.restype = C.c_int
    return lib


@pytest.fixture(scope='module')
def libraries(tmp_path_factory):
    output = tmp_path_factory.mktemp('prefix-page-libraries')
    wrapper = output / 'pages.c'
    wrapper.write_text(
        '#include "' + str(HERE / 'static_cascade.c') + '"\n'
        '#include "' + str(HERE / 'static_prefix_pages.inc') + '"\n'
        'int test_scpp_mask_pages(const uint8_t*m,uint32_t n,uint8_t*p,uint32_t c)'
        '{return scpp_mask_pages(m,n,p,c);}\n'
        'int test_scpp_verify_page(void*p,uint64_t n,const void*d)'
        '{return scpp_verify_page(p,n,d);}\n')
    arch = ['-march=armv8.2-a+dotprod+fp16'] if platform.machine() == 'aarch64' else ['-march=x86-64']
    result = {}
    for bits in (256, 512):
        path = output / f'pages-{bits}.so'
        subprocess.run(['cc', '-O3', *arch, f'-DRC_BITS={bits}', '-Wall', '-Wextra',
                        '-Wno-unused-parameter', '-Wno-misleading-indentation', '-std=c11',
                        '-fopenmp', '-shared', '-fPIC', str(wrapper),
                        str(HERE.parent / 'page_graph/readonly_live.c'), '-o', str(path),
                        '-lm', '-fopenmp', '-luring', '-lroaring', '-lxxhash', '-lpthread', '-lcurl'], check=True)
        result[bits] = bind(BASE.bind(path))
    return result


@pytest.fixture
def page_file(built, source, tmp_path):
    cascade, lib, bits = built
    handle = lib.sc_open(os.fsencode(cascade), os.fsencode(source[3])); assert handle
    path = tmp_path / 'prefix-pages.bin'
    assert lib.sc_prefix_pages_build(handle, os.fsencode(path)) == 0
    try:
        yield cascade, lib, bits, handle, path
    finally:
        lib.sc_close(handle)


def test_page_hashes_include_padding_and_empty_cells(page_file, source):
    cascade, lib, bits, handle, path = page_file
    source_before, cascade_before = BASE.hashes(source[0]), BASE.hashes(cascade)
    pages = lib.sc_prefix_pages_open(handle, os.fsencode(path)); assert pages
    try:
        info = (C.c_uint64 * 3)()
        assert lib.sc_prefix_pages_info(pages, info) == 0
        prefix = (cascade / 'prefix.bin').read_bytes()
        assert info[0] == len(prefix) // 4096
        assert info[1] <= len(prefix) // 4096 * 8 + 256
        assert info[2] == path.stat().st_size == 88 + info[0] * 8
        for number in range(info[0]):
            data = C.create_string_buffer(prefix[number * 4096:(number + 1) * 4096])
            assert lib.test_scpp_verify_page(pages, number, data) == 0
            data[4095] = bytes([data[4095][0] ^ 1])
            assert lib.test_scpp_verify_page(pages, number, data) < 0
        assert lib.test_scpp_verify_page(pages, info[0], C.create_string_buffer(4096)) < 0
        assert lib.test_scpp_verify_page(pages, 0, None) < 0
    finally:
        lib.sc_prefix_pages_close(pages)
    assert BASE.hashes(source[0]) == source_before
    assert BASE.hashes(cascade) == cascade_before


@pytest.mark.parametrize('kind', ['none', 'one', 'boundary', 'dense', 'random'])
def test_page_mask_matches_independent_byte_range_oracle(built, kind):
    _, lib, bits = built
    stride, count = 4 + bits // 8, 351
    mask = np.zeros(count, dtype=np.uint8)
    if kind == 'one':
        mask[7] = 1
    elif kind == 'boundary':
        crossing = next(i for i in range(count) if (i * stride) // 4096 != ((i + 1) * stride - 1) // 4096)
        mask[crossing] = 1
    elif kind == 'dense':
        mask[:] = 1
    elif kind == 'random':
        mask[:] = np.random.default_rng(419).integers(0, 2, count, dtype=np.uint8)
    number = (count * stride + 4095) // 4096
    wanted = np.full(number + 2, 0xA5, dtype=np.uint8)
    found = lib.test_scpp_mask_pages(mask.ctypes.data, count, wanted.ctypes.data, number)
    expected = np.zeros(number, dtype=np.uint8)
    for row in np.flatnonzero(mask):
        lo, hi = int(row) * stride, (int(row) + 1) * stride
        for byte in range(lo, hi):
            expected[byte // 4096] = 1
    np.testing.assert_array_equal(wanted[:number], expected)
    assert found == int(expected.sum())
    np.testing.assert_array_equal(wanted[number:], [0xA5, 0xA5])
    assert lib.test_scpp_mask_pages(mask.ctypes.data, count, wanted.ctypes.data, number - 1) < 0
    assert lib.test_scpp_mask_pages(None, count, wanted.ctypes.data, number) < 0
    assert lib.test_scpp_mask_pages(mask.ctypes.data, count, None, number) < 0
    assert lib.test_scpp_mask_pages(None, 0, None, 0) == 0


@pytest.mark.parametrize('fault', ['header', 'digest', 'truncated', 'trailing'])
def test_corrupt_sidecar_rejected(page_file, fault):
    _, lib, _, handle, path = page_file
    data = bytearray(path.read_bytes())
    if fault == 'header':
        data[16] ^= 1
    elif fault == 'digest':
        data[-1] ^= 1
    elif fault == 'truncated':
        del data[-1]
    else:
        data += b'\0'
    path.write_bytes(data)
    assert not lib.sc_prefix_pages_open(handle, os.fsencode(path))


def test_existing_output_not_overwritten(page_file):
    _, lib, _, handle, path = page_file
    before = path.read_bytes()
    assert lib.sc_prefix_pages_build(handle, os.fsencode(path)) < 0
    assert path.read_bytes() == before


def test_source_copy_or_modified_mtime_rejected(page_file, source, tmp_path):
    cascade, lib, _, _, path = page_file
    copied = tmp_path / 'other-prefix'; shutil.copytree(cascade, copied)
    other = lib.sc_open(os.fsencode(copied), os.fsencode(source[3])); assert other
    try:
        assert not lib.sc_prefix_pages_open(other, os.fsencode(path))
    finally:
        lib.sc_close(other)
    # Build a digest set against the private copy, then change only its timestamp.
    other = lib.sc_open(os.fsencode(copied), os.fsencode(source[3])); assert other
    own = tmp_path / 'own-pages.bin'
    try:
        assert lib.sc_prefix_pages_build(other, os.fsencode(own)) == 0
        stat = (copied / 'prefix.bin').stat()
        os.utime(copied / 'prefix.bin', ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
        assert not lib.sc_prefix_pages_open(other, os.fsencode(own))
    finally:
        lib.sc_close(other)


def test_builder_rejects_corrupt_source_cell(built, source, tmp_path):
    cascade, lib, _ = built
    copied = tmp_path / 'corrupt-prefix'; shutil.copytree(cascade, copied)
    with (copied / 'prefix.bin').open('r+b') as stream:
        first = stream.read(1); stream.seek(0); stream.write(bytes([first[0] ^ 1]))
    handle = lib.sc_open(os.fsencode(copied), os.fsencode(source[3])); assert handle
    output = tmp_path / 'must-not-publish.bin'
    try:
        assert lib.sc_prefix_pages_build(handle, os.fsencode(output)) < 0
        assert not output.exists()
    finally:
        lib.sc_close(handle)
