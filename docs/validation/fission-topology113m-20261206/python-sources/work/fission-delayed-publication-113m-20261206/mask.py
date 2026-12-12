"""Read quiescent exact-mask diagnostics outside the served query timer."""
import ctypes as C
from fissiondb.anchors import _lib

FIELDS=('owned_bytes','mask_queries','budget_fallback_filtered_queries','unfiltered_queries',
        'mask_checked_entries','roaring_checked_entries','build_ns','last_selected_frozen','required_bytes')
FUNCTION=getattr(_lib,'anchor_query_experimental_frozen_filter_stats',None)
if FUNCTION is not None:
    FUNCTION.argtypes=[C.c_void_p,C.POINTER(C.c_uint64)]
    FUNCTION.restype=C.c_int


def stats(query,expected_enabled):
    if not expected_enabled:
        if FUNCTION is not None:raise AssertionError('Graph-only run unexpectedly exposes mask API')
        return None
    if FUNCTION is None:raise AssertionError('Mask run lacks its compiled mask API')
    out=(C.c_uint64*len(FIELDS))()
    if FUNCTION(query._handle,out):raise RuntimeError('Mask diagnostic API failed')
    result=dict(zip(FIELDS,map(int,out)))
    assert result['owned_bytes']==result['required_bytes']>0, 'Mask allocation unexpectedly fell back'
    assert result['budget_fallback_filtered_queries']==0, 'Masked query unexpectedly fell back'
    return result
