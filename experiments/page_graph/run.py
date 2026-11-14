#!/usr/bin/env python3
"""Immutable C page-graph experiment. Build and retrieval are separate processes."""
import os
os.environ.update(OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1')
import argparse
import ctypes as C
import fcntl
import hashlib
import json
from pathlib import Path
import platform
import resource
import subprocess
import sys
import time
import numpy as np

ROOT = Path(__file__).resolve().parents[2]
SOURCE = Path('/root/fission-qdrant10m-aws-20261003/benchmark/collection')
QUERIES = Path('/root/fission-qdrant10m-aws-20261003/queries')

class Stats(C.Structure):
    _fields_ = [(k,C.c_double) for k in ('total_ms','route_ms','read_ms','score_ms','rerank_ms')]+[(k,C.c_uint64) for k in ('pages','bytes','scored','rerank_reads','rerank_bytes','rounds','neighbors','owned_bytes')]

def compile(out):
    flags=['-march=armv8.2-a+dotprod+fp16'] if platform.machine()=='aarch64' else ['-march=x86-64']
    subprocess.run(['cc','-O3',*flags,'-Wall','-Wextra','-Wno-unused-parameter','-Wno-misleading-indentation','-std=c11','-fopenmp','-shared','-fPIC',str(Path(__file__).with_name('page_graph.c')),str(Path(__file__).with_name('readonly_live.c')),'-o',str(out),'-lm','-fopenmp','-luring','-lroaring','-lxxhash','-lpthread','-lcurl'],check=True)

def lib(path):
    l=C.CDLL(str(path.resolve()))
    l.pg_build.argtypes=[C.c_char_p]*3+[C.c_uint32,C.c_uint64,C.c_int];l.pg_build.restype=C.c_int
    l.pg_open.argtypes=[C.c_char_p,C.c_char_p];l.pg_open.restype=C.c_void_p
    l.pg_close.argtypes=[C.c_void_p]
    l.pg_query.argtypes=[C.c_void_p,C.c_void_p]+[C.c_uint32]*4+[C.c_void_p,C.c_void_p,C.POINTER(Stats)];l.pg_query.restype=C.c_int
    l.pg_reference_open.argtypes=[C.c_char_p,C.c_uint32,C.c_uint64];l.pg_reference_open.restype=C.c_void_p
    l.pg_reference_query.argtypes=[C.c_void_p,C.c_void_p,C.c_uint32,C.c_uint32,C.c_void_p,C.c_void_p,C.POINTER(Stats)];l.pg_reference_query.restype=C.c_int
    l.pg_reference_close.argtypes=[C.c_void_p]
    l.pg_portals.argtypes=[C.c_char_p,C.c_char_p];l.pg_portals.restype=C.c_int
    l.pg_directory_build.argtypes=[C.c_char_p];l.pg_directory_build.restype=C.c_int
    l.pg_directory_open.argtypes=[C.c_char_p,C.c_char_p];l.pg_directory_open.restype=C.c_void_p
    l.pg_directory_query.argtypes=[C.c_void_p,C.c_void_p]+[C.c_uint32]*3+[C.c_void_p,C.c_void_p,C.POINTER(Stats)];l.pg_directory_query.restype=C.c_int
    l.pg_directory_close.argtypes=[C.c_void_p]
    return l

def resources():
    cg=Path('/sys/fs/cgroup')/Path('/proc/self/cgroup').read_text().strip().split('::')[-1].lstrip('/')
    r={'maxrss_bytes':resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024,'rss_bytes':int(Path('/proc/self/status').read_text().split('VmRSS:')[1].split()[0])*1024}
    for name in ('memory.current','memory.peak','memory.max','memory.swap.max','memory.events','memory.stat'):
        if (cg/name).exists(): r[name]=(cg/name).read_text().strip()
    return r

def save(path,value):
    temp=path.with_suffix('.tmp');temp.write_text(json.dumps(value,indent=2));temp.replace(path)

def main():
    p=argparse.ArgumentParser();p.add_argument('phase',choices=['build','query','portals','directory']);p.add_argument('--output',type=Path,required=True);p.add_argument('--parent',type=Path)
    p.add_argument('--source',type=Path,default=SOURCE);p.add_argument('--queries',type=Path,default=QUERIES/'queries.npy');p.add_argument('--truth',type=Path,default=QUERIES/'gt-10000000.npz')
    p.add_argument('--threads',type=int,default=16);p.add_argument('--cpu',type=int,default=17);p.add_argument('--count',type=int,default=64);p.add_argument('--start',type=int,default=0)
    p.add_argument('--budgets',type=int,nargs='+',default=[256,512,1024,2048,4096,8192]);p.add_argument('--seeds',type=int,default=64);p.add_argument('--beam',type=int,default=32);p.add_argument('--rerank',type=int,default=400);p.add_argument('--name',default='pilot')
    p.add_argument('--probes',type=int,default=1536);p.add_argument('--diagnostic',action='store_true');p.add_argument('--mode',choices=['page','reference','directory'],default='page');p.add_argument('--library',type=Path)
    a=p.parse_args();out=a.output;library=out/'page_graph.so'
    if a.phase=='directory':
        assert a.library; t=time.monotonic();assert lib(a.library).pg_directory_build(os.fsencode(out))==0
        save(out/'directory-build.json',{'seconds':time.monotonic()-t,'resources':resources(),'bytes':(out/'directory.bin').stat().st_size});return
    if a.phase=='portals':
        assert a.library and a.parent;out.mkdir(parents=True,exist_ok=False);t=time.monotonic()
        assert lib(a.library).pg_portals(os.fsencode(a.parent),os.fsencode(out))==0
        save(out/'build.json',{'parent':str(a.parent),'seconds':time.monotonic()-t,'resources':resources(),'page_file_bytes':(out/'pages.bin').stat().st_size});return
    if a.phase=='build':
        out.mkdir(parents=True,exist_ok=False);compile(library)
        lock=(a.source/'live/live.lock').open('rb')
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        state=a.source/'live/fission.state';before=state.read_bytes();meta=(a.source/'meta.txt').read_text().split()
        provenance={'source':str(a.source),'checkpoint_sha256':hashlib.sha256(before).hexdigest(),'code_stat':list((a.source/'live/fission.codes').stat())[:], 'source_files':{str(x.relative_to(a.source)):{'size':x.stat().st_size,'mtime_ns':x.stat().st_mtime_ns,'inode':x.stat().st_ino} for x in (state,a.source/'live/fission.codes',a.source/'live/live.log')},'seed':int(meta[6]),'input_dim':int(meta[8]),'threads':a.threads,'code_sha256':hashlib.sha256(Path(__file__).with_name('page_graph.c').read_bytes()).hexdigest()}
        save(out/'provenance.json',provenance);save(out/'progress.json',{'phase':'building'})
        t=time.monotonic();rc=lib(library).pg_build(os.fsencode(state),os.fsencode(a.source/'live/fission.codes'),os.fsencode(out),int(meta[8]),int(meta[6]),a.threads)
        assert rc==0,rc;assert state.read_bytes()==before
        for name, expected in provenance['source_files'].items():
            s=(a.source/name).stat()
            assert {'size':s.st_size,'mtime_ns':s.st_mtime_ns,'inode':s.st_ino}==expected
        save(out/'build.json',{'seconds':time.monotonic()-t,'resources':resources(),'page_file_bytes':(out/'pages.bin').stat().st_size,'meta_file_bytes':(out/'meta.bin').stat().st_size,'provenance':provenance});save(out/'progress.json',{'phase':'built'});return
    lock=(a.source/'live/live.lock').open('rb');fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    os.sched_setaffinity(0,{a.cpu});library=a.library or library;l=lib(library);t=time.monotonic()
    m=(a.source/'meta.txt').read_text().split()
    x=l.pg_open(os.fsencode(out),os.fsencode(a.source/'live/live.log')) if a.mode=='page' else l.pg_directory_open(os.fsencode(out),os.fsencode(a.source/'live/live.log')) if a.mode=='directory' else l.pg_reference_open(os.fsencode(a.source),int(m[8]),int(m[6]));assert x
    if a.diagnostic:
        assert a.mode in ('page','directory')
        if a.mode=='directory':l.pg_set_truth=l.pg_directory_set_truth;l.pg_diagnostics=l.pg_directory_diagnostics
        l.pg_set_truth.argtypes=[C.c_void_p,C.c_void_p];l.pg_diagnostics.argtypes=[C.c_void_p,C.c_void_p]
    opening=time.monotonic()-t;q=np.ascontiguousarray(np.load(a.queries)[a.start:a.start+a.count],dtype=np.float32);truth=np.load(a.truth)
    if isinstance(truth,np.lib.npyio.NpzFile):truth=truth['ids']
    truth=truth[a.start:a.start+len(q),:10];results=[];summaries=[]
    for budget in a.budgets:
        subset=[]
        for qi in np.random.default_rng(149).permutation(len(q)):
            ids=np.full(10,2**32-1,np.uint32);scores=np.empty(10,np.float32);st=Stats()
            io_before={k:int(v) for k,v in (line.split(':') for line in Path('/proc/self/io').read_text().splitlines())}
            if a.diagnostic:
                gt=np.ascontiguousarray(truth[qi],dtype=np.uint32);l.pg_set_truth(x,gt.ctypes.data)
            t=time.perf_counter_ns()
            if a.mode=='page':n=l.pg_query(x,q[qi].ctypes.data,budget,a.seeds,a.beam,a.rerank,ids.ctypes.data,scores.ctypes.data,C.byref(st))
            elif a.mode=='directory':n=l.pg_directory_query(x,q[qi].ctypes.data,a.probes,budget,a.rerank,ids.ctypes.data,scores.ctypes.data,C.byref(st))
            else:n=l.pg_reference_query(x,q[qi].ctypes.data,budget,a.rerank,ids.ctypes.data,scores.ctypes.data,C.byref(st))
            ms=(time.perf_counter_ns()-t)/1e6
            assert n==10,n
            io_after={k:int(v) for k,v in (line.split(':') for line in Path('/proc/self/io').read_text().splitlines())}
            row={'query':int(qi)+a.start,'budget':budget,'seeds':a.seeds,'beam':a.beam,'rerank':a.rerank,'ms':ms,'recall':len(set(map(int,ids))&set(map(int,truth[qi])))/10,'ids':ids.tolist(),'scores':scores.tolist(),'stats':{k:getattr(st,k) for k,_ in st._fields_},'physical_read_bytes':io_after['read_bytes']-io_before['read_bytes']}
            if a.diagnostic:
                diagnostic=np.zeros(5,np.uint64);l.pg_diagnostics(x,diagnostic.ctypes.data)
                row['diagnostics']=dict(zip(('gt_seen_mask','gt_rerank_mask','cache_hits','cache_misses','cache_collisions'),map(int,diagnostic)))
            results.append(row);subset.append(row)
            if len(subset)%16==0:save(out/'progress.json',{'phase':'query','name':a.name,'budget':budget,'done':len(subset),'count':len(q)})
        summary={'budget':budget,'recall':float(np.mean([r['recall'] for r in subset])),'p50_ms':float(np.median([r['ms'] for r in subset])),'p95_ms':float(np.percentile([r['ms'] for r in subset],95)),'mean_physical_bytes':float(np.mean([r['physical_read_bytes'] for r in subset])),'mean_codes':float(np.mean([r['stats']['scored'] for r in subset])),'resources':resources()};summaries.append(summary);print(json.dumps({k:v for k,v in summary.items() if k!='resources'}),flush=True)
        with (out/(a.name+'.jsonl')).open('w') as f:
            for row in results:f.write(json.dumps(row)+'\n')
    if a.mode=='page':l.pg_close(x)
    elif a.mode=='directory':l.pg_directory_close(x)
    else:l.pg_reference_close(x)
    save(out/(a.name+'.json'),{'opening_seconds':opening,'results':summaries,'configuration':{k:str(v) if isinstance(v,Path) else v for k,v in vars(a).items()},'library_sha256':hashlib.sha256(library.read_bytes()).hexdigest(),'resources':resources()});save(out/'progress.json',{'phase':'query_complete','name':a.name})

if __name__=='__main__':main()
