"""Check that navigation proxies represent the actual residual score algebra.

These are numeric compatibility tests, not retrieval or performance benchmarks.
The reference uses the stored float16 beta/gain and float32 anchor/query inputs,
then evaluates the identity in float64 so rounding cannot hide a missing term.
"""
import ctypes as C
import importlib.util
from pathlib import Path

import numpy as np
import pytest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    'page_graph_math_runner', ROOT / 'experiments/page_graph/run.py')
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


@pytest.fixture(scope='module')
def decoder(tmp_path_factory):
    path = tmp_path_factory.mktemp('page-graph-math') / 'prototype.so'
    MODULE.compile(path)
    library = C.CDLL(str(path))
    function = library.pg_decode_proxy
    function.argtypes = [C.c_void_p, C.c_void_p, C.c_void_p]
    function.restype = None

    def decode(anchor, code):
        anchor = np.ascontiguousarray(anchor, dtype=np.float32)
        code = np.ascontiguousarray(code, dtype=np.uint8)
        assert anchor.shape == (1024,) and code.shape == (68,)
        output = np.empty(1024, dtype=np.float32)
        function(anchor.ctypes.data, code.ctypes.data, output.ctypes.data)
        return output

    return decode


def encode_fields(beta, gain, signs):
    """Pack an existing code, including actual on-disk float16 rounding."""
    signs = np.asarray(signs)
    assert signs.shape == (512,) and np.all(np.isin(signs, [-1, 1]))
    code = np.empty(68, dtype=np.uint8)
    code[:4] = np.asarray([beta, gain], dtype='<f2').view(np.uint8)
    code[4:] = np.packbits(signs > 0, bitorder='little')
    return code


def fields(code):
    beta, gain = np.frombuffer(code[:4].tobytes(), dtype='<f2').astype(np.float64)
    signs = np.unpackbits(code[4:], bitorder='little').astype(np.float64) * 2 - 1
    return beta, gain, signs


def residual_score(anchor, code, query):
    anchor = anchor.astype(np.float64)
    query = query.astype(np.float64)
    beta, gain, signs = fields(code)
    qa = np.dot(query, anchor)
    return beta * qa + gain * np.dot(query[:512] - qa * anchor[:512], signs)


def unit32(vector):
    vector = np.asarray(vector, dtype=np.float64)
    return np.ascontiguousarray(vector / np.linalg.norm(vector), dtype=np.float32)


def test_proxy_dot_matches_residual_score_for_query_directions(decoder):
    rng = np.random.default_rng(71839)
    for _ in range(32):
        anchor = unit32(rng.normal(size=1024))
        signs = rng.choice([-1, 1], size=512)
        code = encode_fields(rng.uniform(-0.9, 0.95), rng.uniform(0.005, 0.06), signs)
        decoded = decoder(anchor, code).astype(np.float64)
        random_query = unit32(rng.normal(size=1024))
        orthogonal = random_query.astype(np.float64)
        orthogonal -= anchor.astype(np.float64) * (
            np.dot(orthogonal, anchor) / np.dot(anchor.astype(np.float64), anchor))
        tail = np.zeros(1024, dtype=np.float64)
        tail[512:] = anchor[512:]
        for query in (random_query, anchor, unit32(orthogonal), unit32(tail)):
            expected = residual_score(anchor, code, query)
            actual = np.dot(query.astype(np.float64), decoded)
            assert actual == pytest.approx(expected, rel=0, abs=2e-6)


def test_tail_only_query_detects_projection_correction_and_missing_tail(decoder):
    # This anchor is exactly unit length in float32; all terms stay observable.
    anchor = np.full(1024, 1 / 32, dtype=np.float32)
    code = encode_fields(0.75, 0.03125, np.ones(512, dtype=np.int8))
    query = np.zeros(1024, dtype=np.float32)
    query[512:] = np.float32(1 / np.sqrt(512))
    expected = residual_score(anchor, code, query)
    decoded = decoder(anchor, code)
    assert np.dot(query.astype(np.float64), decoded.astype(np.float64)) == pytest.approx(
        expected, rel=0, abs=2e-6)
    assert abs(expected) > 0.1  # A truncated 512d proxy would give zero.
    beta, _, _ = fields(code)
    incorrect_without_projection = beta * np.dot(query.astype(np.float64), anchor)
    assert abs(incorrect_without_projection - expected) > 0.1


def test_page_mean_preserves_mean_beta_projection(decoder):
    rng = np.random.default_rng(2741)
    anchor = unit32(rng.normal(size=1024))
    codes = [encode_fields(rng.uniform(0.2, 0.9), rng.uniform(0.005, 0.04),
                          rng.choice([-1, 1], size=512)) for _ in range(32)]
    mean = np.mean([decoder(anchor, c).astype(np.float64) for c in codes], axis=0)
    mean_beta = np.mean([fields(c)[0] for c in codes])
    assert np.dot(mean, anchor.astype(np.float64)) == pytest.approx(
        mean_beta, rel=0, abs=2e-6)
    query = unit32(rng.normal(size=1024))
    assert np.dot(query.astype(np.float64), mean) == pytest.approx(
        np.mean([residual_score(anchor, c, query) for c in codes]), rel=0, abs=2e-6)


def test_reencoded_mean_is_compared_with_its_own_decoded_proxy(decoder):
    rng = np.random.default_rng(6891)
    anchor = unit32(rng.normal(size=1024))
    codes = [encode_fields(rng.uniform(0.4, 0.9), rng.uniform(0.005, 0.035),
                          rng.choice([-1, 1], size=512)) for _ in range(24)]
    mean = np.mean([decoder(anchor, c).astype(np.float64) for c in codes], axis=0)
    unit = mean / np.linalg.norm(mean)
    beta = np.dot(unit, anchor.astype(np.float64))
    residual = unit - beta * anchor.astype(np.float64)
    signs = np.where(residual[:512] >= 0, 1, -1)
    gain = np.dot(residual, residual) / np.dot(residual[:512], signs)
    code = encode_fields(beta, gain, signs)
    proxy = decoder(anchor, code).astype(np.float64)
    # Reencoding adds quantization error. The identity concerns this new code,
    # not an unjustified equality between its proxy and the original mean.
    for _ in range(16):
        query = unit32(rng.normal(size=1024))
        assert np.dot(query.astype(np.float64), proxy) == pytest.approx(
            residual_score(anchor, code, query), rel=0, abs=2e-6)
