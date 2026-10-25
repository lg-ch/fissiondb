"""Experimental native representative router; arrays remain owned by Python."""
import ctypes as C
from pathlib import Path
import platform
import subprocess
import numpy as np

ROOT=Path(__file__).resolve().parents[2]

def compile_library(output):
    output=Path(output);output.parent.mkdir(parents=True,exist_ok=True)
    flags=['-march=armv8.2-a+dotprod+fp16'] if platform.machine()=='aarch64' else ['-march=x86-64']
    subprocess.run(['cc','-O3',*flags,'-Wall','-Wextra','-Werror','-Wno-misleading-indentation','-shared','-fPIC',
                    str(Path(__file__).with_suffix('.c')),'-o',str(output)],check=True)
    return output

class Router:
    def __init__(self,vectors,scales,*,library,degree=16,build_ef=128):
        self.vectors=np.ascontiguousarray(vectors,dtype=np.int8)
        self.scales=np.ascontiguousarray(scales,dtype=np.float32)
        if self.vectors.ndim!=2 or self.scales.shape!=(len(self.vectors),):raise ValueError('invalid representative arrays')
        if not np.all(np.isfinite(self.scales)) or np.any(self.scales<=0):raise ValueError('scales must be finite and positive')
        self.lib=C.CDLL(str(Path(library).resolve()));self._handle=None;self._work=None
        for name,args,result in [
            ('create',[C.c_void_p,C.c_void_p,C.c_uint32,C.c_uint32,C.c_uint32,C.c_uint32],C.c_void_p),
            ('free',[C.c_void_p],None),('add',[C.c_void_p,C.c_uint32],C.c_int),
            ('repair',[C.c_void_p,C.c_uint32],C.c_int),
            ('query',[C.c_void_p,C.c_void_p,C.c_void_p,C.c_uint32,C.c_void_p,C.c_void_p,C.c_void_p],C.c_int),
            ('exact',[C.c_void_p,C.c_void_p,C.c_void_p,C.c_void_p],C.c_int),
            ('bytes',[C.c_void_p],C.c_uint64)]:
            func=getattr(self.lib,'fission_route_graph_'+name);func.argtypes=args;func.restype=result
        for name,result in [('create',C.c_void_p),('free',None),('bytes',C.c_uint64)]:
            func=getattr(self.lib,'fission_route_work_'+name);func.argtypes=[C.c_void_p];func.restype=result
        self.lib.fission_route_builder_bytes.argtypes=[C.c_void_p];self.lib.fission_route_builder_bytes.restype=C.c_uint64
        self._handle=self.lib.fission_route_graph_create(self.vectors.ctypes.data,self.scales.ctypes.data,*self.vectors.shape,degree,build_ef)
        if not self._handle:raise ValueError('invalid router configuration or allocation failure')
        self._work=self.lib.fission_route_work_create(self._handle)
        if not self._work:self.close();raise MemoryError('router scratch allocation failed')
        self.count=0

    def add(self,count):
        if self.lib.fission_route_graph_add(self._handle,count):raise ValueError('invalid add count')
        self.count=count

    def repair(self,ids):
        for i in ids:
            if self.lib.fission_route_graph_repair(self._handle,int(i)):raise ValueError('invalid repair ID')

    def search(self,q,ef=None,*,work=None):
        q=np.ascontiguousarray(q,dtype=np.int8)
        if q.shape!=(self.vectors.shape[1],):raise ValueError('invalid query width')
        ids=np.empty(2,np.uint32);scores=np.empty(2,np.float32);dots=C.c_uint64()
        if ef is None:rc=self.lib.fission_route_graph_exact(self._handle,q.ctypes.data,ids.ctypes.data,scores.ctypes.data)
        else:rc=self.lib.fission_route_graph_query(self._handle,work or self._work,q.ctypes.data,int(ef),ids.ctypes.data,scores.ctypes.data,C.byref(dots))
        if rc:raise ValueError('query failed (need at least two nodes and a valid ef)')
        return ids,scores,int(dots.value if ef is not None else self.count)

    @property
    def memory(self):
        return dict(graph_bytes=int(self.lib.fission_route_graph_bytes(self._handle)),
                    builder_scratch_bytes=int(self.lib.fission_route_builder_bytes(self._handle)),
                    query_scratch_bytes=int(self.lib.fission_route_work_bytes(self._work)),
                    borrowed_representative_bytes=self.vectors.nbytes+self.scales.nbytes)

    def close(self):
        if self._work:self.lib.fission_route_work_free(self._work);self._work=None
        if self._handle:self.lib.fission_route_graph_free(self._handle);self._handle=None
    def __enter__(self):return self
    def __exit__(self,*_):self.close()


def compile_engine(output,ef=128,*,min_cells=4096,degree=16,build_ef=128):
    """Build a separate opt-in engine; the normal product binary stays exact."""
    output=Path(output);output.parent.mkdir(parents=True,exist_ok=True)
    flags=['-march=armv8.2-a+dotprod+fp16'] if platform.machine()=='aarch64' else ['-march=x86-64']
    graph_flags=[] if ef is None else [f'-DFISSIONDB_EXPERIMENTAL_INGEST_GRAPH_EF={int(ef)}',
        f'-DFISSIONDB_EXPERIMENTAL_INGEST_GRAPH_MIN_CELLS={int(min_cells)}',
        f'-DFISSIONDB_EXPERIMENTAL_INGEST_GRAPH_DEGREE={int(degree)}',
        f'-DFISSIONDB_EXPERIMENTAL_INGEST_GRAPH_BUILD_EF={int(build_ef)}']
    subprocess.run(['cc','-O3',*flags,'-Wall','-Wextra','-Werror','-Wno-unused-parameter','-Wno-misleading-indentation',
        '-std=c11','-fopenmp','-shared','-fPIC',*graph_flags,
        str(ROOT/'src/anchor.c'),str(ROOT/'src/anchor_live.c'),'-o',str(output),
        '-lm','-fopenmp','-luring','-lroaring','-lxxhash','-lpthread','-lcurl'],check=True)
    return output
