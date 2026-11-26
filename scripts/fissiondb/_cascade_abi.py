"""ctypes declarations for the installed cascade engine; no benchmark imports."""

import ctypes as C

from pathlib import Path

class Stats(C.Structure):
    _fields_ = [(k, C.c_double) for k in
                ('total_ms', 'route_ms', 'read_ms', 'score_ms', 'rerank_ms')] + [
        (k, C.c_uint64) for k in
        ('stage1_reads', 'stage1_bytes', 'stage1_scored', 'stage2_reads',
         'stage2_bytes', 'stage2_scored', 'rerank_reads', 'rerank_bytes',
         'owned_bytes')]

def library(path, bits):
    lib = C.CDLL(str(path.resolve()))
    lib.sc_bits.argtypes = []
    lib.sc_bits.restype = C.c_uint32
    if lib.sc_bits() != bits: raise ValueError('Cascade encoding/library mismatch')
    lib.sc_build.argtypes = [C.c_char_p] * 4
    lib.sc_build.restype = C.c_int
    lib.sc_open.argtypes = [C.c_char_p] * 2
    lib.sc_open.restype = C.c_void_p
    lib.sc_reference_open.argtypes = [C.c_char_p] * 3
    lib.sc_reference_open.restype = C.c_void_p
    lib.sc_reference_prepare.argtypes = [C.c_void_p, C.c_uint32, C.c_uint32]
    lib.sc_reference_prepare.restype = C.c_int
    lib.sc_query.argtypes = [C.c_void_p, C.c_void_p] + [C.c_uint32] * 3 + [
        C.c_void_p, C.c_void_p, C.POINTER(Stats)]
    lib.sc_query.restype = C.c_int
    lib.sc_reference_query.argtypes = [C.c_void_p, C.c_void_p] + [C.c_uint32] * 2 + [
        C.c_void_p, C.c_void_p, C.POINTER(Stats)]
    lib.sc_reference_query.restype = C.c_int
    for name in ('sc_close', 'sc_reference_close'):
        getattr(lib, name).argtypes = [C.c_void_p]
        getattr(lib, name).restype = None
    lib.rc_configure_io.argtypes = [C.c_void_p] + [C.c_uint32] * 4
    lib.rc_configure_io.restype = C.c_int
    return lib

class CategoryStats(C.Structure):
    _fields_ = [(k, C.c_uint64) for k in (
        'directory_bytes', 'scratch_bytes', 'metadata_reads', 'metadata_bytes',
        'eligible_cells', 'matched_assignments', 'decoded_assignments', 'metadata_ns')]

def bind(path, bits=256):
    lib = library(path, bits)
    lib.sc_category_build.argtypes = [C.c_void_p, C.c_char_p, C.c_char_p, C.c_uint32]
    lib.sc_category_build.restype = C.c_int
    lib.sc_category_open.argtypes = [C.c_void_p, C.c_char_p]
    lib.sc_category_open.restype = C.c_void_p
    lib.sc_category_close.argtypes = [C.c_void_p]
    lib.sc_category_close.restype = None
    lib.sc_category_info.argtypes = [C.c_void_p, C.POINTER(C.c_uint64)]
    lib.sc_category_info.restype = C.c_int
    lib.sc_query_filtered.argtypes = [C.c_void_p, C.c_void_p] + [C.c_uint32] * 3 + [
        C.POINTER(C.c_void_p), C.POINTER(C.c_uint32), C.POINTER(C.c_uint32), C.c_uint32,
        C.c_void_p, C.c_void_p, C.POINTER(Stats), C.POINTER(CategoryStats)]
    lib.sc_query_filtered.restype = C.c_int
    return lib
