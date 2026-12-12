"""ctypes adapter for opt-in frozen-anchor routing; no implicit lazy builds."""
import ctypes as C
import time
from fissiondb.anchors import _lib

FIELDS = ('calls','rows','normalization_ns','route_ns','append_ns','graph_rows',
          'scan_rows','graph_dots','owned_bytes','build_ns','build_calls','route_lock_wait_ns')
_lib.anchor_index_experimental_frozen_prepare.argtypes = [C.c_void_p,C.c_uint32,C.c_uint32,C.c_uint32]
_lib.anchor_index_experimental_frozen_prepare.restype = C.c_int
_lib.anchor_index_experimental_frozen_stats.argtypes = [C.c_void_p,C.POINTER(C.c_uint64)]
_lib.anchor_index_experimental_frozen_stats.restype = C.c_int


def stats(index):
    out = (C.c_uint64*len(FIELDS))()
    if _lib.anchor_index_experimental_frozen_stats(index._handle,out):
        raise RuntimeError('Cannot read experimental frozen-routing counters')
    return dict(zip(FIELDS,map(int,out)))


def prepare(index,profile):
    before = time.monotonic()
    if _lib.anchor_index_experimental_frozen_prepare(index._handle,profile['ef'],profile['degree'],profile['build_ef']):
        raise RuntimeError('Frozen routing preparation failed; refusing silent fallback')
    return {'wall_seconds':time.monotonic()-before,'profile':profile,'stats':stats(index)}


def difference(after,before):
    return {key:after[key]-before[key] for key in FIELDS if key != 'owned_bytes'}
