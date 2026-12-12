#!/usr/bin/env python3
"""Memory-only DEEP control: frozen parameters, targeted verified eviction, private overlays.

No latency or throughput qualification. No calibration. Checks the original
64 validation results unchanged using a fresh cgroup and private metadata.
Payload page residency is verified with mincore before native open. Shared
interpreter/library cache is outside this payload-residency guarantee.
"""
import argparse
import ctypes as C
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import time

import numpy as np
from prepare import atomic, identity, memory

WORK=Path(__file__).resolve().parent
ROOT=WORK.parents[2]


def require(ok,message):
    if not ok: raise ValueError(message)


def sha(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda:f.read(1024*1024),b''): h.update(block)
    return h.hexdigest()


def read(path):return json.loads(Path(path).read_text())


def resident(path):
    """mincore touches no file data; mapping covers <=64 MiB per syscall."""
    libc=C.CDLL(None,use_errno=True)
    libc.mmap.argtypes=[C.c_void_p,C.c_size_t,C.c_int,C.c_int,C.c_int,C.c_long]
    libc.mmap.restype=C.c_void_p
    libc.mincore.argtypes=[C.c_void_p,C.c_size_t,C.c_void_p];libc.mincore.restype=C.c_int
    libc.munmap.argtypes=[C.c_void_p,C.c_size_t];libc.munmap.restype=C.c_int
    page=os.sysconf('SC_PAGE_SIZE');size=Path(path).stat().st_size;present=0;pages=0
    with Path(path).open('rb',buffering=0) as f:
        for first in range(0,size,64*1024*1024):
            count=min(size-first,64*1024*1024);n=(count+page-1)//page
            address=libc.mmap(None,count,0,1,f.fileno(),first)
            if address==C.c_void_p(-1).value:raise OSError(C.get_errno(),'mmap')
            try:
                flags=(C.c_ubyte*n)()
                if libc.mincore(address,count,flags)!=0:raise OSError(C.get_errno(),'mincore')
                present+=sum(x&1 for x in flags);pages+=n
            finally:
                if libc.munmap(address,count)!=0:raise OSError(C.get_errno(),'munmap')
    return dict(pages=pages,resident_pages=present,page_size=page,bytes=size)


def check_limits():
    observed=memory()
    require(isinstance(observed.get('memory.max'),int) and 0<observed['memory.max']<=4_000_000_000,'Actual 4 GB cap required')
    require(observed['memory.swap.max']==observed['memory.swap.current']==0,'Swap enabled or used')
    require(all(observed['memory.events'].get(k)==0 for k in ('oom','oom_kill','oom_group_kill')),'OOM detected')
    require(set(os.sched_getaffinity(0))=={5},'CPU 5 affinity required')
    return observed


def verify(contract):
    for path,expected in contract['identities'].items():require(identity(Path(path))==expected,'Source identity changed: '+path)
    for path,expected in contract['sha256'].items():require(sha(path)==expected,'Source SHA changed: '+path)


def prepare(args):
    proof=args.proof.resolve(strict=True);measure=args.measurement.resolve(strict=True);library=args.library.resolve(strict=True)
    output=args.output.absolute();require(not output.exists() and not output.is_symlink(),'New output required')
    prep=read(proof/'preparation.json');binding=read(proof/'binding.json');measured=read(measure/'measurement-contract.json');frozen=read(measure/'frozen.json')
    require(prep['status']=='complete' and read(measure/'report.json')['status']=='complete','Pilot incomplete')
    require(sha(proof/'binding.json')==measured['binding_sha256'],'Original binding changed')
    require(sha(library)==measured['native_library_sha256'],'Must use the original measured library')
    require(frozen['validation_seen'] is False,'Missing pre-validation freeze')
    sources=[Path(prep[k]) for k in ('base','index','residual','live')]
    require(not any(output.resolve()==p or output.resolve().is_relative_to(p) for p in sources),'Output intersects source')
    require(prep['count'] in (1_000_000,10_000_000) and prep['dimensions']==96,'Only the two completed pilots are admitted')
    require(shutil.disk_usage(output.parent).free>=50_000_000_000+Path(prep['live'],'base-tags.bin').stat().st_size,'Disk reserve')
    paths=list(binding['small_sha256'])+[str(library),str(proof/'binding.json'),str(measure/'frozen.json'),str(measure/'queries.jsonl'),str(measure/'measurement-contract.json')]
    hashes={p:sha(p) for p in paths}
    for p,digest in binding['small_sha256'].items():require(hashes[p]==digest,'Small binding mismatch')
    identities=binding['large_identities']
    for p,expected in identities.items():require(identity(Path(p))==expected,'Large binding mismatch')
    require(sha(Path(prep['live'])/'base-tags.bin')==prep['metadata']['sha256'],'Source tags mismatch')
    output.mkdir();live=output/'live';live.mkdir()
    for name in ('base-tags.bin','ordered-fields.json'):
        dst=live/name;shutil.copyfile(Path(prep['live'])/name,dst)
        with dst.open('rb') as f:os.fsync(f.fileno())
        require(sha(dst)==sha(Path(prep['live'])/name),'Private metadata differs')
        hashes[str(dst)]=sha(dst)
    runtime_files=[Path(prep['base']),Path(prep['residual'])/'res512.bin',Path(prep['residual'])/'residual.meta']
    runtime_files += [Path(prep['index'])/name for name in ('meta.txt','anchors.bin','offs.bin','scale.bin','blocks.bin') if (Path(prep['index'])/name).exists()]
    runtime_files += [live/'base-tags.bin',live/'ordered-fields.json']
    source_code=[Path(__file__),WORK/'prepare.py']+sorted((ROOT/'scripts/fissiondb').glob('*.py'))
    hashes.update({str(p):sha(p) for p in source_code})
    contract=dict(status='prepared',scope=__doc__,proof=str(proof),measurement=str(measure),library=str(library),output=str(output),
        count=prep['count'],dimensions=96,index=prep['index'],base=prep['base'],residual=prep['residual'],live=str(live),
        chosen={k:frozen['chosen'][k] for k in ('nprobe','rerank')},identities=identities,sha256=hashes,
        runtime_files=list(map(str,runtime_files)),prepared_ns=time.time_ns())
    verify(contract);atomic(output/'contract.json',contract)
    print(json.dumps(dict(status='prepared',output=str(output),contract_sha256=sha(output/'contract.json'))))


def run(args):
    output=args.output.resolve(strict=True);contract=read(output/'contract.json')
    require(contract['status']=='prepared' and contract['output']==str(output),'Prepared contract mismatch')
    claim=output/'run-claimed.json'
    with claim.open('x') as f:json.dump(dict(started_ns=time.time_ns(),pid=os.getpid(),contract_sha256=sha(output/'contract.json')),f);f.flush();os.fsync(f.fileno())
    handle=query=None;rows=[];samples={}
    try:
        samples['before_checks']=check_limits();verify(contract)
        proof=Path(contract['proof']);vectors=np.load(proof/'query-vectors.npy',allow_pickle=False);cases=read(proof/'cases.json')
        old=[json.loads(line) for line in (Path(contract['measurement'])/'queries.jsonl').read_text().splitlines()]
        baseline={r['query_id']:r for r in old if r['repeat']==0}
        require(len(baseline)==64 and len(cases)==80,'Validation shape differs')
        evictions=[]
        for path in contract['runtime_files']:
            with open(path,'rb',buffering=0) as f:os.posix_fadvise(f.fileno(),0,0,os.POSIX_FADV_DONTNEED)
            state=resident(path);evictions.append(dict(path=path,**state))
        atomic(output/'eviction.json',dict(method='POSIX_FADV_DONTNEED then non-touching mincore',files=evictions))
        require(all(r['resident_pages']==0 for r in evictions),'A runtime payload still has resident pages after targeted eviction')
        samples['after_eviction_before_import']=check_limits()
        os.environ['FISSIONDB_ANCHOR_LIBRARY']=contract['library'];sys.path.insert(0,str(ROOT/'scripts'))
        from fissiondb import AnchorIndex
        handle=AnchorIndex(contract['index'],contract['base'],residual_dir=contract['residual'],live_dir=contract['live'],
                           ordered_fields={'published_at':'timestamp'},auto_pack_bytes=0)
        require(handle.count==contract['count'] and handle.dim==96,'Native shape differs')
        samples['after_open']=check_limits()
        query=handle.context(nprobe=contract['chosen']['nprobe'],rerank=contract['chosen']['rerank'],threads=1,memory_bytes=1_000_000_000)
        query.residual_io(direct=True)
        with (output/'queries.jsonl').open('x') as raw:
            for i,case in enumerate(cases):
                if case['split']!='validation':continue
                ids,scores,_=query.search(vectors[i],where=case['where']);ids=list(map(int,ids));scores=list(map(float,scores))
                expected=baseline[case['query_id']]
                require(ids==expected['ids'] and scores==expected['scores'],'Frozen result differs: '+str(case['query_id']))
                row=dict(query_id=case['query_id'],ids=ids,scores=scores,original_result_identical=True)
                rows.append(row);raw.write(json.dumps(row,allow_nan=False)+'\n');raw.flush();os.fsync(raw.fileno())
        require(len(rows)==64 and len({r['query_id'] for r in rows})==64,'Incomplete validation coverage')
        samples['after_queries']=check_limits();query.close();query=None;handle.close();handle=None
        samples['after_close']=check_limits()
        # Terminal checks after close are retained separately; their reads can only increase the recorded peak.
        verify(contract);samples['after_post_checks']=check_limits()
        result=dict(status='pass',scope='Memory control only; no latency/QPS measurement or calibration',count=contract['count'],
            chosen=contract['chosen'],queries=64,all_ids_scores_match_original=True,memory_samples=samples,
            peak_cgroup_bytes=max(v['memory.peak'] for v in samples.values()),peak_rss_bytes=max(v['rss_peak_bytes'] for v in samples.values()),
            runtime_payload_pages_resident_before_open=0,limitation='Interpreter and native shared-library pages may be shared or charged to other cgroups; payload eviction was verified before open',
            source_bindings_unchanged=True,contract_sha256=sha(output/'contract.json'),finished_ns=time.time_ns())
        atomic(output/'report.json',result);print(json.dumps(result))
    except BaseException as exc:
        atomic(output/'failure.json',dict(status='failed',error=repr(exc),queries=len(rows),memory_samples=samples,memory=memory()));raise
    finally:
        if query is not None:query.close()
        if handle is not None:handle.close()
        atomic(output/'terminal-memory.json',memory())

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('mode',choices=('prepare','run'))
    p.add_argument('--proof',type=Path);p.add_argument('--measurement',type=Path);p.add_argument('--library',type=Path)
    p.add_argument('--output',type=Path,required=True);a=p.parse_args()
    if a.mode=='prepare':require(a.proof is not None and a.measurement is not None and a.library is not None,'Explicit preparation inputs required')
    prepare(a) if a.mode=='prepare' else run(a)
