"""Explicit opt-in C adapter; exports into a closed, private reusable bank."""
import ctypes as C
import time
from fissiondb.anchors import _lib

EXPORT_FIELDS=('generation','total_count','journal_end','deleted','requests',
    'journal_prefix_reused','journal_bytes_copied','journal_prefix_verify_bytes_read',
    'code_source_bytes_read','code_bank_bytes_read','code_bytes_written','state_bytes_written',
    'base_tags_shared_bytes','total_ns','writer_lock_held_ns','fission_cells','fission_records',
    'fullcopy_reason_flags','code_bytes','fission_chunks','journal_xxh64','code_xxh64',
    'state_xxh64','seal_bytes')
LOAD_FIELDS=('readonly','generation','prepared_loads','fission_replay_records',
    'fission_rebuild_calls','logical_replay_records','logical_replay_bytes','logical_replay_ns',
    'total_count','journal_end','deleted','requests')
_lib.anchor_index_experimental_publish_generation.argtypes=[C.c_void_p,C.c_char_p,C.c_uint64,C.POINTER(C.c_uint64)]
_lib.anchor_index_experimental_publish_generation.restype=C.c_int
_lib.anchor_index_experimental_generation_stats.argtypes=[C.c_void_p,C.POINTER(C.c_uint64)]
_lib.anchor_index_experimental_generation_stats.restype=C.c_int


def export(index, bank, generation):
    out=(C.c_uint64*len(EXPORT_FIELDS))()
    started=time.monotonic_ns()
    rc=_lib.anchor_index_experimental_publish_generation(index._handle,str(bank).encode(),generation,out)
    ended=time.monotonic_ns()
    result=dict(zip(EXPORT_FIELDS,map(int,out)))
    result.update(rc=rc,call_start_ns=started,call_end_ns=ended,call_seconds=(ended-started)/1e9)
    if rc:
        exc=RuntimeError(f'Native generation export failed rc={rc}; bank is preserved, no automatic retry')
        exc.export_evidence=result
        raise exc
    return result


def stats(index):
    out=(C.c_uint64*len(LOAD_FIELDS))()
    rc=_lib.anchor_index_experimental_generation_stats(index._handle,out)
    if rc:
        raise RuntimeError(f'Native generation stats failed rc={rc}')
    return dict(zip(LOAD_FIELDS,map(int,out)))


def require_prepared(index, manifest):
    observed=stats(index)
    expected=manifest['native']
    assert observed['readonly']==1 and observed['prepared_loads']==1, observed
    assert observed['fission_replay_records']==observed['fission_rebuild_calls']==0, observed
    for name in ('generation','total_count','journal_end','deleted','requests'):
        assert observed[name]==expected[name], (name,observed[name],expected[name])
    return observed
