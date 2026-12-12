#!/usr/bin/env python3
"""Exact filtered FP64 oracle over immutable served FP16 rows.

Disjoint category/date buckets select documents and queries before GEMM.
Near-cutoff candidates are rescored with one canonical FP64 dot reduction,
then ordered by score descending / document ID ascending. Resume is explicit
and bound to the immutable source and query/predicate panel. This prepares
truth only; it never measures served latency or changes an existing oracle.
"""
import argparse
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import struct
import time

import numpy as np
from prepare import atomic,identity,memory

DAY=86400_000_000
EPOCH=1704067200_000_000
VERSION='filtered-bucket-fp64-v1'


def require(value,message):
    if not value:raise ValueError(message)


def sha_file(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as f:
        for chunk in iter(lambda:f.read(1024*1024),b''):h.update(chunk)
    return h.hexdigest()


def metadata(first,count):
    ids=np.arange(first,first+count,dtype=np.uint64)
    category=((ids*np.uint64(2654435761)>>np.uint64(31))&np.uint64(1)).astype('<u4')
    days=((ids*np.uint64(11400714819323198485)>>np.uint64(32))%np.uint64(365)).astype('<i8')
    dates=EPOCH+days*DAY
    valid=(ids%11!=0).astype('u1')
    return category,dates,valid


def normalized(values):
    values=np.asarray(values,dtype=np.float64)
    norm=np.sqrt(np.einsum('ij,ij->i',values,values))
    require(np.isfinite(values).all() and np.isfinite(norm).all() and np.all(norm>0),
            'Nonfinite or zero vector in source/query panel')
    values/=norm[:,None]
    return values


def validate_cases(cases,nq):
    require(isinstance(cases,list) and len(cases)==nq and 0<nq<=1024,'Invalid query/predicate count')
    for case in cases:
        require(type(case['category']) is int and case['category'] in (0,1),'Category must be0/1')
        require(type(case['lower']) is int and type(case['upper']) is int and
                -(2**63)<=case['lower']<case['upper']<2**63,'Invalid integer date interval')
        if 'where' in case:
            require(case['where']=={'bench_group2':'g'+str(case['category']),
                    'published_at':{'gte':case['lower'],'lt':case['upper']}},'Predicate representations disagree')


def buckets(cases):
    groups=[]
    for category in (0,1):
        cuts=sorted({case[bound] for case in cases if case['category']==category for bound in ('lower','upper')})
        for low,high in zip(cuts,cuts[1:]):
            active=tuple(i for i,case in enumerate(cases) if case['category']==category and
                         case['lower']<=low and case['upper']>=high)
            if not active:continue
            if groups and groups[-1][0]==category and groups[-1][2]==low and groups[-1][3]==active:
                previous=groups.pop();groups.append((category,previous[1],high,active))
            else:groups.append((category,low,high,active))
    return groups


def select_top(values,query,local,selected,first,best_ids,best_scores,k,guard):
    if len(local)>k:
        cutoff=np.partition(local,len(local)-k)[len(local)-k]
        # Both GEMM and canonical sums have <=gamma_d absolute rounding error
        # for unit vectors (sum(abs(products))<=1). 4*d+32 eps bounds their
        # difference conservatively and retains every potentially better row.
        take=np.flatnonzero(local>=cutoff-guard)
    else:take=np.arange(len(local))
    chosen=selected[take]
    canonical=np.einsum('ij,j->i',values[chosen],query,optimize=False)
    ids=np.concatenate((best_ids,(chosen+first).astype('<u4')))
    scores=np.concatenate((best_scores,canonical))
    order=np.lexsort((ids,-scores))[:k]
    return ids[order],scores[order],len(take)


def oracle(base,vectors,cases,proof,*,chunk_rows=32768,checkpoint_chunks=32,top_k=10,resume=False,stop_after_chunks=None):
    """Prepare private exact truth; a controlled stop is useful for resume tests."""
    base=Path(base).resolve(strict=True);proof=Path(proof).absolute()
    require(type(chunk_rows) is int and 1<=chunk_rows<=262144,'Invalid bounded chunk size')
    require(type(checkpoint_chunks) is int and 1<=checkpoint_chunks<=1024,'Invalid checkpoint interval')
    require(type(top_k) is int and 1<=top_k<=100,'Invalid top_k')
    vectors=np.asarray(vectors)
    require(vectors.ndim==2 and vectors.shape[1]<=1024,'Invalid query shape')
    nq,d=vectors.shape;validate_cases(cases,nq)
    queries=normalized(vectors.astype(np.float64))
    source_identity=identity(base)
    with base.open('rb') as f:n,dim=struct.unpack('<II',f.read(8))
    require(0<n<2**32-1 and dim==d and base.stat().st_size==8+n*d*2,'Invalid FP16 corpus shape')
    contract=dict(version=VERSION,source=source_identity,count=n,dimensions=d,queries=nq,top_k=top_k,
        query_sha256=hashlib.sha256(np.ascontiguousarray(vectors).tobytes()).hexdigest(),query_dtype=str(vectors.dtype),
        cases_sha256=hashlib.sha256(json.dumps(cases,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest(),
        chunk_rows=chunk_rows,checkpoint_chunks=checkpoint_chunks,numpy_version=np.__version__,
        source_code_sha256=sha_file(__file__),normalization='float64 L2 normalization of served FP16 rows, identical einsum norm',
        scoring='eligible-only GEMM, near-cutoff canonical np.einsum FP64 rescore, score descending then ID ascending')
    if proof.exists():require(resume,'Existing output requires explicit --resume')
    else:proof.mkdir(parents=True)
    with (proof/'oracle.lock').open('a+b') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        state_path=proof/'oracle-progress.json';contract_path=proof/'oracle-contract.json'
        if contract_path.exists():require(json.loads(contract_path.read_text())==contract,'Resume contract/source changed')
        else:
            require(not resume,'Cannot adopt an output without its owned contract')
            atomic(contract_path,contract)
        if (proof/'oracle.json').exists():
            result=json.loads((proof/'oracle.json').read_text())
            require(result.get('status')=='complete' and sha_file(proof/'truth.npz')==result['artifact_sha256'],
                    'Existing completed truth changed')
            return result
        prior=json.loads(state_path.read_text()) if state_path.exists() else None
        if prior:
            require(resume and prior.get('contract_sha256')==sha_file(contract_path),'Invalid checkpoint contract')
            first=int(prior['documents']);require(0<=first<=n and (first==n or first%chunk_rows==0),'Invalid checkpoint coverage')
            best_ids=[np.asarray(ids,dtype='<u4') for ids in prior['best_ids']]
            best_scores=[np.asarray(scores,dtype=np.float64) for scores in prior['best_scores']]
            eligible=np.asarray(prior['eligible'],dtype=np.uint64)
            require(len(best_ids)==len(best_scores)==len(eligible)==nq,'Invalid checkpoint query shape')
            for ids,scores in zip(best_ids,best_scores):
                require(len(ids)==len(scores)<=top_k and len(set(map(int,ids)))==len(ids) and
                        np.all(ids<first) and np.isfinite(scores).all(),'Invalid checkpoint winners')
            elapsed_prior=float(prior['elapsed_seconds']);pairs=int(prior['scored_pairs']);rescored=int(prior['rescored_candidates'])
        else:
            first=0;best_ids=[np.empty(0,dtype='<u4') for _ in cases];best_scores=[np.empty(0,dtype=np.float64) for _ in cases]
            eligible=np.zeros(nq,dtype=np.uint64);elapsed_prior=0.;pairs=rescored=0
        began=time.monotonic();start_document=first;contract_sha=sha_file(contract_path)
        groups=buckets(cases);guard=(4*d+32)*np.finfo(np.float64).eps
        def checkpoint(documents,status='running'):
            atomic(state_path,dict(status=status,contract_sha256=contract_sha,documents=documents,total=n,
                eligible=eligible.tolist(),best_ids=[x.tolist() for x in best_ids],best_scores=[x.tolist() for x in best_scores],
                scored_pairs=pairs,rescored_candidates=rescored,elapsed_seconds=elapsed_prior+time.monotonic()-began,
                memory=memory(),resumed_from=start_document))
        try:
            completed_chunks=0
            with base.open('rb',buffering=0) as source:
                source.seek(8+first*d*2)
                for block_first in range(first,n,chunk_rows):
                    count=min(chunk_rows,n-block_first);raw=source.read(count*d*2)
                    require(len(raw)==count*d*2,'Short source read')
                    values=normalized(np.frombuffer(raw,'<f2').reshape(count,d).astype(np.float64))
                    category,dates,present=metadata(block_first,count)
                    for cat,lower,upper,active in groups:
                        selected=np.flatnonzero((category==cat)&(present!=0)&(dates>=lower)&(dates<upper))
                        if not len(selected):continue
                        local=values[selected] @ queries[list(active)].T
                        pairs+=len(selected)*len(active)
                        for column,q in enumerate(active):
                            eligible[q]+=len(selected)
                            best_ids[q],best_scores[q],candidates=select_top(values,queries[q],local[:,column],selected,
                                block_first,best_ids[q],best_scores[q],top_k,guard)
                            rescored+=candidates
                    os.posix_fadvise(source.fileno(),8+block_first*d*2,len(raw),os.POSIX_FADV_DONTNEED)
                    completed_chunks+=1;first=block_first+count
                    if completed_chunks%checkpoint_chunks==0 or first==n:
                        require(identity(base)==source_identity,'Source changed before checkpoint')
                        checkpoint(first)
                    if stop_after_chunks is not None and completed_chunks>=stop_after_chunks and first<n:
                        checkpoint(first,'paused_for_test');return dict(status='paused_for_test',documents=first)
            require(identity(base)==source_identity,'Source changed during scan')
            require(all(len(ids)==top_k for ids in best_ids),'Insufficient eligible truth rows')
            # Re-read final winners from the immutable base; identical canonical
            # reduction must reproduce all retained scores before publication.
            max_rescore_delta=0.
            with base.open('rb',buffering=0) as source:
                for q,ids in enumerate(best_ids):
                    raw=b''.join(os.pread(source.fileno(),d*2,8+int(i)*d*2) for i in ids)
                    values=normalized(np.frombuffer(raw,'<f2').reshape(top_k,d).astype(np.float64))
                    scores=np.einsum('ij,j->i',values,queries[q],optimize=False)
                    max_rescore_delta=max(max_rescore_delta,float(np.max(np.abs(scores-best_scores[q]))))
                    require(np.array_equal(scores,best_scores[q]),'Final canonical rescore differs')
                    order=np.lexsort((ids,-scores));best_ids[q],best_scores[q]=ids[order],scores[order]
            require(identity(base)==source_identity,'Source changed during final rescore')
            temporary=proof/('truth.npz.tmp-'+str(time.time_ns()))
            with temporary.open('xb') as f:
                np.savez(f,ids=np.stack(best_ids),scores=np.stack(best_scores),eligible=eligible)
                f.flush();os.fsync(f.fileno())
            os.replace(temporary,proof/'truth.npz')
            fd=os.open(proof,os.O_RDONLY|os.O_DIRECTORY)
            try:os.fsync(fd)
            finally:os.close(fd)
            result=dict(status='complete',documents=n,queries=nq,precision='float64',metric='cosine of served FP16 rows',
                filtered=True,algorithm=VERSION,top_k=top_k,elapsed_seconds=elapsed_prior+time.monotonic()-began,
                scored_pairs=pairs,dense_pairs=n*nq,scored_pair_fraction=pairs/(n*nq),rescored_candidates=rescored,
                buckets=len(groups),roundoff_guard=guard,final_rescore_max_abs_delta=max_rescore_delta,
                memory=memory(),contract_sha256=contract_sha,source_identity=source_identity,
                artifact_sha256=sha_file(proof/'truth.npz'),resumed_from=start_document)
            checkpoint(n,'complete');atomic(proof/'oracle.json',result)
            return result
        except BaseException as exc:
            atomic(proof/('failure-'+str(time.time_ns())+'.json'),dict(status='failed',error=repr(exc),
                durable_checkpoint=read_progress(state_path),memory=memory()))
            raise


def read_progress(path):
    if not path.exists():return None
    p=json.loads(path.read_text());return dict(documents=p['documents'],status=p['status'],elapsed_seconds=p['elapsed_seconds'])


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--base',type=Path,required=True);p.add_argument('--vectors',type=Path,required=True)
    p.add_argument('--cases',type=Path,required=True);p.add_argument('--output',type=Path,required=True)
    p.add_argument('--chunk-rows',type=int,default=32768);p.add_argument('--checkpoint-chunks',type=int,default=32)
    p.add_argument('--resume',action='store_true');args=p.parse_args()
    vector_identity=identity(args.vectors);case_identity=identity(args.cases)
    result=oracle(args.base,np.load(args.vectors,allow_pickle=False),json.loads(args.cases.read_text()),args.output,
                  chunk_rows=args.chunk_rows,checkpoint_chunks=args.checkpoint_chunks,resume=args.resume)
    require(identity(args.vectors)==vector_identity and identity(args.cases)==case_identity,'Query inputs changed while computing')
    print(json.dumps(result,allow_nan=False))

if __name__=='__main__':main()
