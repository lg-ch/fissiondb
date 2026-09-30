import os
os.environ.update(OMP_NUM_THREADS='1',OPENBLAS_NUM_THREADS='1')
import ctypes as C
import hashlib,json,random,sys,time
from pathlib import Path
import numpy as np

mode=sys.argv[1]
repo=Path('/root/FissionDB-autocap-dev' if mode=='baseline' else '/root/FissionDB-float-release')
data=Path('/root/mangrove-datasets/msmarco-e78737fe')
out=Path('/root/fission-float-arm-20260930');out.mkdir(exist_ok=True)
assert os.sched_getaffinity(0)=={5}
cg=Path('/sys/fs/cgroup')/Path('/proc/self/cgroup').read_text().strip().split('::')[1].lstrip('/')
assert 999000000<=int((cg/'memory.max').read_text())<=1000000000
assert (cg/'memory.swap.max').read_text().strip()=='0'
class Stats(C.Structure):
    _fields_=[(k,C.c_double) for k in ('anchor_ms','io_ms','score_ms','rerank_ms','total_ms')]+[(k,C.c_uint64) for k in ('entries','bytes')]
lib=C.CDLL(str(repo/'libfissiondb_anchor.so'))
lib.anchor_index_open.argtypes=[C.c_char_p,C.c_char_p,C.c_int];lib.anchor_index_open.restype=C.c_void_p
lib.anchor_index_enable_residual.argtypes=[C.c_void_p,C.c_char_p]
lib.anchor_query_create.argtypes=[C.c_void_p,C.c_int,C.c_int,C.c_int,C.c_uint64,C.c_char_p,C.c_int];lib.anchor_query_create.restype=C.c_void_p
lib.anchor_query_search.argtypes=[C.c_void_p,C.c_void_p,C.c_int,C.c_void_p,C.c_void_p,C.c_void_p]
lib.anchor_query_residual_io.argtypes=[C.c_void_p,C.c_int,C.c_int,C.c_int]
idx=lib.anchor_index_open(os.fsencode(data/'index-200k'),os.fsencode(data/'base.f16bin'),1);assert idx
assert lib.anchor_index_enable_residual(idx,os.fsencode(data/'residual-200k'))==0
ctx=lib.anchor_query_create(idx,1536,400,1,900000000,None,0);assert ctx
assert lib.anchor_query_residual_io(ctx,64,1,1)==0
z=np.load('/root/mangrove-robust-calibration/workload.npz');queries=z['queries'];gt=z['ids']
selected=np.flatnonzero(z['partitions']=='validation').tolist();assert len(selected)==600
random.Random(62926).shuffle(selected)
fds=[os.open(data/p,os.O_RDONLY) for p in ('base.f16bin','residual-200k/res512.bin')]
rows=[]
for qi in selected:
    for fd in fds:os.posix_fadvise(fd,0,0,os.POSIX_FADV_DONTNEED)
    q=np.ascontiguousarray(queries[qi],np.float32);ids=np.zeros(10,np.uint32);scores=np.zeros(10,np.float32);st=Stats()
    start=time.perf_counter()
    assert lib.anchor_query_search(ctx,q.ctypes.data,10,ids.ctypes.data,scores.ctypes.data,C.byref(st))==10
    rows.append(dict(query=int(qi),ms=1000*(time.perf_counter()-start),ids=ids.tolist(),scores=scores.tolist(),recall=len(set(ids.tolist())&set(gt[qi].tolist()))/10,stats={k:getattr(st,k) for k,_ in Stats._fields_}))
report=dict(mode=mode,affinity=[5],queries=600,library_sha256=hashlib.sha256((repo/'libfissiondb_anchor.so').read_bytes()).hexdigest(),p50_ms=float(np.median([r['ms'] for r in rows])),p95_ms=float(np.percentile([r['ms'] for r in rows],95)),recall=float(np.mean([r['recall'] for r in rows])),mean_stages={k:float(np.mean([r['stats'][k] for r in rows])) for k,_ in Stats._fields_},rows=rows,resources={k:(cg/k).read_text().strip() for k in ('memory.max','memory.peak','memory.events')})
(out/(mode+'.json')).write_text(json.dumps(report,indent=2))
if mode=='new':
    old=json.loads((out/'baseline.json').read_text())
    assert all(a['ids']==b['ids'] and a['scores']==b['scores'] and a['stats']['entries']==b['stats']['entries'] and a['stats']['bytes']==b['stats']['bytes'] for a,b in zip(old['rows'],rows))
print(json.dumps({k:v for k,v in report.items() if k!='rows'}),flush=True)
