"""Read-only qualification of frozen-anchor routing, before any validation writes."""
import ctypes as C
import hashlib
import json
import math
import os
from pathlib import Path
import resource
import statistics
import time
import numpy as np

W=Path(__file__).resolve().parent
P=json.loads((W/'protocol.json').read_text())
CFG=json.loads((W.parent/'fission-live-113m-20261205/config.json').read_text())
LIB=W/'native/libfission-frozen-instrumented.so'

def memory():
    cg=Path('/sys/fs/cgroup')/next(x.split(':',2)[2] for x in Path('/proc/self/cgroup').read_text().splitlines() if x.startswith('0:')).lstrip('/')
    out={n:(cg/n).read_text().strip() for n in ('memory.max','memory.peak','memory.swap.max','memory.swap.current','memory.events')}
    out['rss_peak_bytes']=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024
    assert int(out['memory.max'])<=2_000_000_000 and out['memory.swap.max']==out['memory.swap.current']=='0'
    events=dict(x.split() for x in out['memory.events'].splitlines())
    assert all(events[n]=='0' for n in ('oom','oom_kill','oom_group_kill'))
    return out

def identity(p):
    s=Path(p).stat();return dict(path=str(p),device=s.st_dev,inode=s.st_ino,bytes=s.st_size,mtime_ns=s.st_mtime_ns,ctime_ns=s.st_ctime_ns)

def save(name,value):
    p=W/name
    with p.open('x') as f:json.dump(value,f,indent=2);f.write('\n');f.flush();os.fsync(f.fileno())

l=C.CDLL(str(LIB));l.anchor_index_open.argtypes=[C.c_char_p,C.c_char_p,C.c_int];l.anchor_index_open.restype=C.c_void_p
l.anchor_index_close.argtypes=[C.c_void_p]
l.anchor_index_experimental_frozen_prepare.argtypes=[C.c_void_p,C.c_uint32,C.c_uint32,C.c_uint32]
l.anchor_index_experimental_frozen_stats.argtypes=[C.c_void_p,C.POINTER(C.c_uint64)]
l.anchor_index_experimental_frozen_route_pair.argtypes=[C.c_void_p,C.c_void_p,C.POINTER(C.c_uint32),C.POINTER(C.c_uint32),C.POINTER(C.c_uint64)]
paths=[Path(CFG['base'])]+[Path(CFG['index'])/n for n in ('meta.txt','anchors.bin','offs.bin','scale.bin','blocks.bin')]
before=list(map(identity,paths));memory();s=time.monotonic()
h=l.anchor_index_open(CFG['index'].encode(),CFG['base'].encode(),1)
assert h
opening=time.monotonic()-s
try:
    q=P['routing_qualification'];first,last=q['source_rows'];fd=os.open(CFG['base'],os.O_RDONLY)
    try:raw=os.pread(fd,(last-first)*CFG['dim']*2,8+first*CFG['dim']*2)
    finally:os.close(fd)
    vv=np.frombuffer(raw,'<f2').reshape(last-first,CFG['dim']).astype(np.float32)
    result=[]
    with (W/'routing-raw.jsonl').open('x') as out:
        for ef in q['efs']:
            s=time.monotonic();assert l.anchor_index_experimental_frozen_prepare(h,ef,q['degree'],q['build_ef'])==0
            prep=time.monotonic()-s
            timings=[];dotcounts=[];top1=pair=0
            for i,v in enumerate(vv):
                g=(C.c_uint32*2)();e=(C.c_uint32*2)();dots=C.c_uint64()
                t=time.perf_counter();rc=l.anchor_index_experimental_frozen_route_pair(h,v.ctypes.data,g,e,C.byref(dots));elapsed=(time.perf_counter()-t)*1000
                assert rc==0;timings.append(elapsed);dotcounts.append(dots.value)
                top1+=g[0]==e[0];pair+=list(g)==list(e)
                out.write(json.dumps(dict(ef=ef,source_id=first+i,graph=list(g),exact=list(e),dots=dots.value,graph_plus_exact_ms=elapsed))+'\n')
            out.flush();os.fsync(out.fileno())
            st=(C.c_uint64*12)();assert l.anchor_index_experimental_frozen_stats(h,st)==0
            row=dict(ef=ef,prepare_seconds=prep,samples=len(vv),top1_agreement=top1/len(vv),pair_agreement=pair/len(vv),mean_dots=statistics.mean(dotcounts),graph_plus_exact_median_ms=statistics.median(timings),native_stats=list(st),memory=memory())
            result.append(row);print(json.dumps(row),flush=True)
    passing=[r for r in result if r['pair_agreement']>=.995]
    chosen=(passing or result[-1:])[0]
    assert before==list(map(identity,paths))
    report=dict(status='complete',scope='frozen-anchor routing agreement only; diagnostic timings include both graph and exhaustive reference, not ingestion speed',opening_seconds=opening,qualification=result,chosen_ef=chosen['ef'],criterion_met=bool(passing),degree=q['degree'],build_ef=q['build_ef'],source_identity=before,library_sha256=hashlib.sha256(LIB.read_bytes()).hexdigest(),protocol_sha256=hashlib.sha256((W/'protocol.json').read_bytes()).hexdigest(),memory=memory())
    save('routing-preflight.json',report)
    save('routing-choice.json',{k:report[k] for k in ('chosen_ef','criterion_met','degree','build_ef','library_sha256','protocol_sha256')})
finally:l.anchor_index_close(h)
