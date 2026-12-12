"""Read-only reuse of the previously verified native normalization helper."""
import ctypes as C
import numpy as np
from measure import CONFIG
class Normalizer:
    def __init__(self):
        self.library = C.CDLL(CONFIG['normalizer_library'])
        self.library.normalize_rows.argtypes = [C.c_void_p,C.c_int,C.c_int,C.c_int]
        self.library.normalize_rows.restype = C.c_int
    def __call__(self, values, *, query=False):
        out = np.array(values,dtype=np.float32,order='C',copy=True)
        if out.ndim != 2 or self.library.normalize_rows(out.ctypes.data,*out.shape,int(query)):
            raise ValueError('Invalid normalization input')
        return out
