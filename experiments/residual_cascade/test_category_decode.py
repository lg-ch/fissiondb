"""Property checks for lossless packed predicate kernels, independent of ANN."""
import ctypes as C
from pathlib import Path
import platform
import subprocess

import numpy as np
import pytest

HERE = Path(__file__).resolve().parent


@pytest.fixture(scope='module')
def decoder(tmp_path_factory):
    path = tmp_path_factory.mktemp('category-decode')
    source = path / 'decode.c'
    source.write_text('#include "' + str(HERE / 'static_cascade.c') + '"\n' + r'''
int fixture_decode(uint32_t C,uint32_t palette,uint32_t bits,uint32_t count,
                   const uint8_t*data,const uint32_t*selected,uint32_t n,
                   uint8_t*mask,int scalar){
    ScCatCell cell={.count=count,.palette=palette,.bits=bits};
    ScCategory column={.h={.C=C},.cells=&cell};
    ScCatPlan plan={.sorted=(uint32_t*)selected,.counts={n},.scalar=scalar};
    for(uint32_t j=0;j<n;j++)if(selected[j]>=C)return -2;
    int result=scc_apply_mask(&plan,&column,0,data,mask,0);
    free(plan.lookup);return result;
}
''')
    flags = ['-march=armv8.2-a+dotprod+fp16'] if platform.machine() == 'aarch64' else ['-march=x86-64']
    library = path / 'decode.so'
    subprocess.run(['cc', '-O3', *flags, '-DRC_BITS=256', '-shared', '-fPIC',
                    '-std=c11', '-fopenmp', str(source),
                    str(HERE.parent / 'page_graph/readonly_live.c'), '-o', str(library),
                    '-lm', '-luring', '-lroaring', '-lxxhash', '-lpthread', '-lcurl'], check=True)
    lib = C.CDLL(str(library))
    lib.fixture_decode.argtypes = [C.c_uint32] * 4 + [C.c_void_p, C.c_void_p, C.c_uint32, C.c_void_p, C.c_int]
    lib.fixture_decode.restype = C.c_int
    return lib


def payload(values, bits, palette=()):
    result = bytearray(len(palette) * 4 + (len(values) * bits + 7) // 8 + 8)
    result[:len(palette) * 4] = np.asarray(palette, dtype='<u4').tobytes()
    start = len(palette) * 4
    for i, value in enumerate(values):
        bit = i * bits
        packed = int(value) << (bit & 7)
        for b in range(4):
            result[start + bit // 8 + b] |= (packed >> (8 * b)) & 255
    return np.frombuffer(result, dtype=np.uint8)


def apply(decoder, cardinality, bits, values, selected, *, palette=(), initial=None, scalar=0):
    data = payload(values, bits, palette)
    selected = np.asarray(sorted(set(selected)), dtype=np.uint32)
    mask = np.ones(len(values), dtype=np.uint8) if initial is None else np.array(initial, dtype=np.uint8)
    rc = decoder.fixture_decode(cardinality, len(palette), bits, len(values),
                                data.ctypes.data, selected.ctypes.data, len(selected), mask.ctypes.data, scalar)
    return rc, mask


@pytest.mark.parametrize('bits', range(1, 21))
@pytest.mark.parametrize('selected_count', [0, 1, 2, 9])
def test_global_widths_tails_missing_and_existing_mask(decoder, bits, selected_count):
    cardinality = min((1 << bits) - 1, 1_000_000)
    rng = np.random.default_rng(1300 + bits * 11 + selected_count)
    for count in (0, 1, 7, 8, 9, 31, 68, 513):
        values = rng.integers(0, cardinality + 1, count, dtype=np.uint32)
        selected = rng.integers(0, cardinality, selected_count, dtype=np.uint32)
        initial = rng.integers(0, 2, count, dtype=np.uint8)
        expected = initial & np.isin(values, selected).astype(np.uint8)
        actual = apply(decoder, cardinality, bits, values, selected, initial=initial)
        slow = apply(decoder, cardinality, bits, values, selected, initial=initial, scalar=1)
        assert actual[0] == slow[0] == 0
        np.testing.assert_array_equal(actual[1], expected)
        np.testing.assert_array_equal(actual[1], slow[1])


@pytest.mark.parametrize('size', [1, 2, 3, 4, 5, 17, 129, 300])
@pytest.mark.parametrize('selected_count', [0, 1, 2, 9])
def test_local_dictionary_predicate_translation(decoder, size, selected_count):
    rng = np.random.default_rng(2500 + size * 11 + selected_count)
    cardinality = 1_000_000
    palette = np.sort(rng.choice(cardinality, size, replace=False)).astype(np.uint32)
    if size > 2:
        palette[-1] = cardinality  # Missing sentinel is valid but never selected.
    bits = (size - 1).bit_length()
    values = rng.integers(0, size, 517, dtype=np.uint32)
    selected = palette[:min(selected_count, size)]
    selected = selected[selected < cardinality]
    initial = rng.integers(0, 2, len(values), dtype=np.uint8)
    expected = initial & np.isin(palette[values], selected).astype(np.uint8)
    for scalar in (0, 1):
        actual = apply(decoder, cardinality, bits, values, selected, palette=palette, initial=initial, scalar=scalar)
        assert actual[0] == 0
        np.testing.assert_array_equal(actual[1], expected)


@pytest.mark.parametrize('bits', [2, 7, 14, 20])
def test_invalid_global_code_rejected_even_when_already_masked(decoder, bits):
    cardinality = (1 << bits) - 2
    values = np.zeros(73, np.uint32)
    values[31] = cardinality + 1
    for scalar in (0, 1):
        assert apply(decoder, cardinality, bits, values, [0], initial=np.zeros(73, np.uint8), scalar=scalar)[0] == -1


@pytest.mark.parametrize('palette', [(7, 4), (4, 4), (4, 101)])
def test_invalid_palette_rejected(decoder, palette):
    for scalar in (0, 1):
        assert apply(decoder, 100, 1, [0, 1, 0], [4], palette=palette, scalar=scalar)[0] == -1


def test_invalid_palette_ordinal_rejected(decoder):
    for scalar in (0, 1):
        assert apply(decoder, 1000, 2, [0, 1, 3], [4], palette=[4, 7, 999], scalar=scalar)[0] == -1


def test_all_one_bit_bytes_expand_exactly(decoder):
    values = np.array([(byte >> bit) & 1 for byte in range(256) for bit in range(8)], np.uint32)
    for selected in ([], [0], [1], [0, 1]):
        actual = apply(decoder, 2, 1, values, selected, palette=[0, 1])
        assert actual[0] == 0
        np.testing.assert_array_equal(actual[1], np.isin(values, selected).astype(np.uint8))
