#!/usr/bin/env python3
"""Private DEEP CRUD/fission qualification beside immutable measured artifacts.

This is functional validation using targeted predicates and ID constraints,
not ANN recall, throughput, served latency, or crash-recovery qualification.
Every mutation is confined to a fresh private overlay. Frozen vectors, index,
residual and measured metadata are read-only inputs, verified before/after.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import sys
import time

import numpy as np
from prepare import atomic,identity,memory
from oracle_filtered import metadata

WORK=Path(__file__).resolve().parent
ROOT=WORK.parents[2]


def require(value,message):
    if not value:raise ValueError(message)


def sha(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as f:
        for chunk in iter(lambda:f.read(1024*1024),b''):h.update(chunk)
    return h.hexdigest()


def resources(limit):
    value=memory()
    require(isinstance(value.get('memory.max'),int) and 0<value['memory.max']<=limit,'An actual total preparation cgroup is required')
    require(value['memory.swap.max']==value['memory.swap.current']==0,'Swap enabled/used')
    require(all(value['memory.events'].get(k)==0 for k in ('oom','oom_kill','oom_group_kill')),'OOM detected')
    return value


def normalized(vector):
    v=np.asarray(vector,dtype='f8');return v/np.linalg.norm(v)


def run(args):
    base,index_dir,residual,source_live,library=(p.resolve(strict=True) for p in
        (args.base,args.index,args.residual,args.source_live,args.library))
    output=args.output.absolute()
    require(not output.exists() and not output.is_symlink(),'Output must be a new private attempt')
    for source_dir in (index_dir,residual,source_live):
        require(not output.resolve().is_relative_to(source_dir),'Output must be outside all measured artifact directories')
    require(output.resolve()!=base,'Output cannot be the corpus')
    prep_path=args.preparation.resolve(strict=True);prep=json.loads(prep_path.read_text())
    require(prep['status']=='complete','Source preparation incomplete')
    require((str(base),str(index_dir),str(residual),str(source_live))==
            (prep['base'],prep['index'],prep['residual'],prep['live']),'Explicit inputs differ from preparation')
    require(identity(base)==prep['base_identity'],'Base differs from preparation')
    with base.open('rb') as f:n,d=struct.unpack('<II',f.read(8))
    require(n==prep['count'] and d==prep['dimensions'] and n>=2048 and base.stat().st_size==8+n*d*2,'Invalid served corpus shape')
    require(160<=args.bulk_count<=1024 and args.bulk_count+1000<=n,'Bulk count outside small functional pilot range')
    require(shutil.disk_usage(output.parent if output.parent.exists() else WORK).free>=args.reserve_bytes+(source_live/'base-tags.bin').stat().st_size,
            'Metadata copy would violate disk reserve')
    initial_resources=resources(args.memory_max)
    inputs={str(p):identity(p) for p in (base,residual/'res512.bin',source_live/'base-tags.bin')}
    small=[prep_path,index_dir/'meta.txt',index_dir/'anchors.bin',index_dir/'offs.bin',index_dir/'scale.bin',
           residual/'residual.meta',source_live/'ordered-fields.json',library]
    small_sha={str(p):sha(p) for p in small}
    require(sha(source_live/'base-tags.bin')==prep['metadata']['sha256'],'Measured tags SHA differs')
    output.mkdir(parents=True);live=output/'live';live.mkdir()
    contract=dict(status='running',scope=__doc__,count=n,dimensions=d,inputs=inputs,small_sha256=small_sha,
        output=str(output),library=str(library),memory_max=args.memory_max,nprobe=args.nprobe,rerank=args.rerank,
        bulk_count=args.bulk_count,capacity=64,source_code_sha256=sha(__file__),initial_memory=initial_resources,
        started_ns=time.time_ns())
    atomic(output/'contract.json',contract)
    # Full private copies, never hardlinks: adding a link changes measured ctime.
    for name in ('base-tags.bin','ordered-fields.json'):
        target=live/name;shutil.copyfile(source_live/name,target)
        with target.open('rb') as f:os.fsync(f.fileno())
        require(sha(target)==sha(source_live/name),'Private metadata copy differs')
    os.environ['FISSIONDB_ANCHOR_LIBRARY']=str(library);sys.path.insert(0,str(ROOT/'scripts'))
    from fissiondb import AnchorIndex,IdempotencyConflict
    marker='crud_'+str(time.time_ns());moved=marker+'_moved';bulk_marker=marker+'_bulk';tail_marker=marker+'_tail'
    # Distinguish adjacent integer microseconds beyond float64's exact domain.
    stamp=2**53+12345
    rows=[];checks=[];max_vector_error=0.;handle=None;query=None
    def record(operation,**detail):
        row=dict(sequence=len(rows),operation=operation,**detail);rows.append(row)
        with (output/'operations.jsonl').open('a') as f:f.write(json.dumps(row,allow_nan=False)+'\n');f.flush();os.fsync(f.fileno())
    def opened():
        return AnchorIndex(index_dir,base,residual_dir=residual,live_dir=live,ordered_fields={'published_at':'timestamp'},
                           fission_cell_capacity=64,fission_max_cells=300000,auto_pack_bytes=0,auto_compact_bytes=0)
    def context():
        q=handle.context(nprobe=args.nprobe,rerank=args.rerank,threads=1,memory_bytes=512_000_000)
        q.residual_io(direct=True);return q
    def search(label,vector,where,expected,allowed=None):
        ids,scores,stats=query.search(vector,where=where,top_k=10,allowed_ids=allowed)
        require(set(map(int,ids))==set(expected),label+': filtered IDs differ')
        require(np.isfinite(scores).all(),label+': invalid scores')
        checks.append(dict(check=label,where=where,allowed_ids=allowed,ids=list(map(int,ids)),scores=list(map(float,scores)),native=stats))
    def vector_matches(doc_id,expected,label):
        nonlocal max_vector_error
        observed=handle.get_vector(doc_id)
        error=float(np.max(np.abs(normalized(observed)-normalized(expected))));max_vector_error=max(max_vector_error,error)
        require(error<2e-4,label+': stored vector differs from expected FP16-normalized payload')
        checks.append(dict(check=label,id=doc_id,max_abs_normalized_error=error))
    def absent(doc_id,label):
        try:handle.get_vector(doc_id)
        except ValueError:checks.append(dict(check=label,id=doc_id,access_rejected=True))
        else:raise ValueError(label+': deleted vector is accessible')
    def original_where(doc_id):
        category,dates,present=metadata(doc_id,1);require(present[0]!=0,'Selected base target has missing date')
        return {'bench_group2':'g'+str(int(category[0])),'published_at':{'gte':int(dates[0]),'lt':int(dates[0])+1}}
    base_update,base_delete,base_absent=17,19,23
    meta_a={'bench_group2':marker,'published_at':stamp}
    meta_b={'bench_group2':marker,'published_at':stamp+1}
    try:
        handle=opened();query=context();require(handle.count==n and handle.deleted_count==0,'Private overlay must start empty')
        vectors={doc_id:handle.get_vector(doc_id).copy() for doc_id in (base_update,base_delete,base_absent,29,101,103)}
        np.savez(output/'source-vectors.npz',**{str(k):v for k,v in vectors.items()})
        search('base initially visible with original category/date',vectors[base_delete],original_where(base_delete),[base_delete],[base_delete])
        live_a=handle.insert(vectors[101],meta_a,idempotency_key=marker+'_a');require(live_a==n,'First allocated ID is wrong')
        record('insert',id=live_a,metadata=meta_a)
        same=handle.insert(vectors[101],meta_a,idempotency_key=marker+'_a');require(same==live_a and handle.count==n+1,'Insert retry duplicated a document')
        record('insert_retry',id=same)
        live_b=handle.insert(vectors[103],meta_b,idempotency_key=marker+'_b');require(live_b==n+1,'Second allocated ID is wrong')
        record('insert',id=live_b,metadata=meta_b)
        search('integer date lower included and upper excluded beyond2^53',vectors[101],
               {'bench_group2':marker,'published_at':{'gte':stamp,'lt':stamp+1}},[live_a])
        search('adjacent integer microsecond stays distinct',vectors[103],
               {'bench_group2':marker,'published_at':{'gte':stamp+1,'lt':stamp+2}},[live_b])
        replacement=-vectors[base_delete]
        updated={'bench_group2':moved,'published_at':stamp+2}
        handle.update(live_a,replacement,updated);record('update_live_vector_category_date',id=live_a,metadata=updated)
        vector_matches(live_a,replacement,'updated live vector')
        search('old live category/date no longer matches',vectors[101],{'bench_group2':marker,'published_at':stamp},[])
        search('updated live category/date matches',replacement,{'bench_group2':moved,'published_at':stamp+2},[live_a])
        require(handle.insert(vectors[101],meta_a,idempotency_key=marker+'_a')==live_a,'Old insertion receipt disappeared after update')
        vector_matches(live_a,replacement,'insert retry does not undo update')
        try:handle.insert(vectors[29],meta_a,idempotency_key=marker+'_a')
        except IdempotencyConflict:record('conflicting_idempotency_payload_rejected',id=live_a)
        else:raise ValueError('Idempotency conflict was accepted')
        handle.update(base_update,-vectors[101],meta_b);record('update_base_vector_category_date',id=base_update,metadata=meta_b)
        vector_matches(base_update,-vectors[101],'updated base vector')
        search('old base metadata removed',vectors[base_update],original_where(base_update),[],[base_update])
        search('base override enters new integer-date filter',vectors[103],{'bench_group2':marker,'published_at':stamp+1},[base_update,live_b])
        handle.set_metadata(live_b,{'bench_group2':marker});record('remove_live_date',id=live_b)
        search('missing date fails exists',vectors[103],{'bench_group2':marker,'published_at':{'exists':True}},[base_update])
        handle.set_metadata(live_b,meta_b);record('restore_live_date',id=live_b)
        handle.set_metadata(base_absent,{});record('clear_base_metadata',id=base_absent)
        search('base metadata clearing removes original filter',vectors[base_absent],original_where(base_absent),[],[base_absent])
        for target in (base_delete,live_a):
            handle.delete(target);record('delete',id=target);handle.delete(target);record('repeat_delete',id=target);absent(target,'deleted ID cannot be fetched')
        search('deleted original base absent from search',vectors[base_delete],original_where(base_delete),[],[base_delete])
        search('deleted live absent from changed filter',replacement,{'bench_group2':moved,'published_at':stamp+2},[])
        require(handle.insert(vectors[101],meta_a,idempotency_key=marker+'_a')==live_a,'Deleted insertion receipt disappeared')
        absent(live_a,'insert retry does not resurrect deleted ID')
        try:handle.update(live_a,replacement,updated)
        except OSError:record('update_deleted_rejected',id=live_a)
        else:raise ValueError('Update resurrected a deleted ID')
        # A small real-vector batch forces adaptive cells to cross capacity64.
        with base.open('rb') as f:
            f.seek(8+1000*d*2);raw=f.read(args.bulk_count*d*2)
        bulk_vectors=np.frombuffer(raw,'<f2').reshape(args.bulk_count,d).astype('f4')
        bulk_metadata=[{'bench_group2':bulk_marker,'published_at':stamp+3} for _ in range(args.bulk_count)]
        bulk_keys=[marker+'_bulk_'+str(i) for i in range(args.bulk_count)]
        bulk_ids=handle.insert_batch(bulk_vectors,bulk_metadata,idempotency_keys=bulk_keys,group_commit=True)
        require(np.array_equal(bulk_ids,np.arange(n+2,n+2+args.bulk_count,dtype='u4')),'Bulk allocated IDs are not contiguous')
        record('insert_bulk',first=int(bulk_ids[0]),count=len(bulk_ids))
        handle.flush_fission();split_state=handle.stats()
        require(split_state['fission']['splits']>0 and split_state['fission']['pending_cells']==split_state['fission']['preparing']==0,
                'Adaptive split did not complete')
        record('fission_drained',stats=split_state)
        search('bulk target remains visible after split',bulk_vectors[0],{'bench_group2':bulk_marker,'published_at':stamp+3},[int(bulk_ids[0])],[int(bulk_ids[0])])
        query.close();query=None;handle.pack_live();record('checkpoint')
        tail=handle.insert(vectors[29],{'bench_group2':tail_marker,'published_at':stamp+4},idempotency_key=marker+'_tail')
        require(tail==n+2+args.bulk_count,'Tail ID incorrect');record('insert_after_checkpoint',id=tail)
        before=handle.stats();require(before['allocated_count']==n+3+args.bulk_count and before['deleted_count']==2,'Final live counters differ')
        handle.close();handle=None
        # Ordinary close/reopen durability; this is deliberately not a SIGKILL test.
        handle=opened();query=context();after=handle.stats()
        for key in ('allocated_count','deleted_count','idempotency_records'):require(before[key]==after[key],'Reopen changed '+key)
        vector_matches(base_update,-vectors[101],'base update persisted after reopen')
        vector_matches(live_b,vectors[103],'live survivor persisted after reopen')
        for target in (base_delete,live_a):absent(target,'deletion persisted after reopen')
        search('category/date overrides persisted',vectors[103],{'bench_group2':marker,'published_at':stamp+1},[base_update,live_b])
        search('tail insert persisted',vectors[29],{'bench_group2':tail_marker,'published_at':stamp+4},[tail])
        require(handle.insert(vectors[101],meta_a,idempotency_key=marker+'_a')==live_a,'Deleted idempotency record not durable')
        require(handle.insert(bulk_vectors[0],bulk_metadata[0],idempotency_key=bulk_keys[0])==int(bulk_ids[0]),'Bulk idempotency record not durable')
        absent(live_a,'retry after reopen does not resurrect')
        record('reopen_validated',stats=after)
        query.close();query=None;handle.close();handle=None
        for path,expected in inputs.items():require(identity(Path(path))==expected,'Measured immutable source changed: '+path)
        for path,expected in small_sha.items():require(sha(path)==expected,'Measured small artifact/library changed: '+path)
        final_resources=resources(args.memory_max)
        result=dict(status='pass',scope='Functional CRUD and ordinary reopen on a private Fission overlay; no served latency/ANN recall claim',
            base_count=n,dimensions=d,new_ids=3+args.bulk_count,deleted_ids=[base_delete,live_a],
            modified_base_ids=[base_update,base_absent],operation_records=len(rows),checks=checks,
            max_abs_normalized_vector_error=max_vector_error,stats_before_close=before,stats_after_reopen=after,
            private_metadata_sha256=sha(live/'base-tags.bin'),immutable_sources_unchanged=True,small_sha256=small_sha,
            memory=final_resources,contract_sha256=sha(output/'contract.json'),finished_ns=time.time_ns())
        atomic(output/'report.json',result);print(json.dumps(result,allow_nan=False))
    except BaseException as exc:
        atomic(output/'failure.json',dict(status='failed',error=repr(exc),operation_records=len(rows),checks=checks,memory=memory()))
        raise
    finally:
        if query is not None:query.close()
        if handle is not None:handle.close()
        atomic(output/'terminal-memory.json',memory())

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for name in ('base','index','residual','source-live','preparation','library','output'):p.add_argument('--'+name,type=Path,required=True)
    p.add_argument('--nprobe',type=int,required=True);p.add_argument('--rerank',type=int,default=400)
    p.add_argument('--bulk-count',type=int,default=160);p.add_argument('--memory-max',type=int,default=4_000_000_000)
    p.add_argument('--reserve-bytes',type=int,default=50_000_000_000)
    a=p.parse_args();require(a.nprobe>0 and a.rerank>=10 and 0<a.memory_max<=8_000_000_000 and a.reserve_bytes>=0,'Invalid controls');run(a)
