"""One query stream with asynchronous opening of an immutable prepared bank.

A bank is never reused until its old reader is closed. CURRENT is switched only
between complete queries after the new bank has passed coherent-state checks.
"""
import hashlib
import json
import os
from pathlib import Path
import queue
import threading
import time
import traceback

import numpy as np
from generation import require_prepared
from measure import CONFIG,WORK,Sources,call,limits,open_index,workload
from protocol_helpers import append,publish,sha


def thread_io():
    p=Path(f'/proc/self/task/{threading.get_native_id()}/io')
    return {k:int(v) for k,v in (line.split(':',1) for line in p.read_text().splitlines())}


def file_size(path):
    return Path(path).stat().st_size if Path(path).exists() else None


def close_bundle(bundle):
    bundle['query'].close()
    bundle['index'].close()


def check_targets(index,query,manifest,sources,cases):
    """Fast deterministic cutover gate; independent full-panel oracle is later."""
    checked=[]
    for item in manifest['checks']:
        doc=item['id'];source=item['source_id'];vector=sources.vectors(source,1)[0]
        if item['deleted']:
            ids,_,_=query.search(vector,allowed_ids=[doc])
            assert list(map(int,ids))==[], ('deleted search hit',doc)
            try:index.get_vector(doc)
            except ValueError:pass
            else:raise AssertionError(('deleted vector remained readable',doc))
        else:
            ids,scores,_=query.search(vector,allowed_ids=[doc])
            assert list(map(int,ids))==[doc] and abs(float(scores[0])-1)<4e-6
            actual=index.get_vector(doc).astype(np.float64)
            expected=vector.astype(np.float64);expected/=np.linalg.norm(expected)
            assert float(np.max(np.abs(actual-expected)))<4e-6
        meta=item['metadata'];date=meta.get('published_at')
        predicates=[]
        if not item['deleted']:
            assert date is not None and meta['bench_group2'] in ('g0','g1')
            exact={'bench_group2':meta['bench_group2'],'published_at':{'gte':date,'lt':date+1}}
            wrong_category={'bench_group2':'g1' if meta['bench_group2']=='g0' else 'g0','published_at':{'gte':date,'lt':date+1}}
            wrong_date={'bench_group2':meta['bench_group2'],'published_at':{'gte':date+1,'lt':date+2}}
            predicates=[exact,wrong_category,wrong_date]
        for where in predicates:
            ids,_,_=query.search(vector,allowed_ids=[doc],where=where)
            meta=item['metadata'];date=meta.get('published_at')
            matches=(not item['deleted'] and meta.get('bench_group2')==where['bench_group2'] and
                     date is not None and where['published_at']['gte']<=date<where['published_at']['lt'])
            assert list(map(int,ids))==([doc] if matches else []), (doc,where,list(map(int,ids)),matches)
        checked.append({'id':doc,'deleted':item['deleted'],'predicate_checks':len(predicates)})
    return checked


def load_bundle(command,sources,cases,event):
    manifest_path=Path(command['manifest'])
    assert sha(manifest_path)==command['manifest_sha256']
    manifest=json.loads(manifest_path.read_text())
    assert manifest['generation']==command['generation']
    bank=Path(manifest['bank'])
    assert sha(bank/'generation.seal')==manifest['seal_sha256']
    for name,evidence in manifest['small_files'].items():
        assert sha(bank/name)==evidence['sha256'], (bank/name,'changed prior to reader open')
    started=time.monotonic_ns();before=thread_io()
    event({'event':'load_started','generation':manifest['generation'],'time_ns':started,'bank':str(bank)})
    index=open_index(live=bank,prepare_routing=False)
    query=None
    try:
        opened=time.monotonic_ns();after=thread_io()
        observed=require_prepared(index,manifest)
        query=index.context(nprobe=12288,rerank=400,threads=1,memory_bytes=1_000_000_000)
        query.residual_io(direct=True)
        checked=check_targets(index,query,manifest,sources,cases)
        ready=time.monotonic_ns()
        bundle={'manifest':manifest,'manifest_path':str(manifest_path),
            'manifest_sha256':command['manifest_sha256'],'index':index,'query':query,
            'load_start_ns':started,'open_end_ns':opened,'ready_ns':ready,'load_stats':observed,
            'target_checks':checked,'open_thread_io_delta':{k:after[k]-before[k] for k in before},
            'live_rows_bytes_after_open':file_size(bank/'live.rows')}
        event({'event':'loaded','generation':manifest['generation'],'time_ns':ready,
            'manifest_sha256':command['manifest_sha256'],'opening_seconds':(opened-started)/1e9,
            'validation_seconds':(ready-opened)/1e9,'native':observed,
            'open_thread_io_delta':bundle['open_thread_io_delta'],
            'live_rows_bytes_after_open':bundle['live_rows_bytes_after_open'],
            'target_checks':checked,'memory':limits()})
        return bundle
    except BaseException:
        if query is not None:query.close()
        index.close()
        raise


def run():
    truth,cases=workload();validation=list(map(int,np.flatnonzero(truth['splits']=='validation')))
    calibration=list(map(int,np.flatnonzero(truth['splits']=='calibration')))
    assert len(validation)==64 and len(calibration)==16
    sources=Sources();ready=queue.Queue(maxsize=1);stop=threading.Event();event_lock=threading.Lock()
    failures=[];current=None;loader=None
    counts={};first_responses={};last_response=None;max_response_gap=0.0
    with (WORK/'reader-transitions.jsonl').open('x') as events,(WORK/'queries.jsonl').open('x') as raw:
        def event(value):
            with event_lock:append(events,value,durable=True)
        try:
            initial=json.loads((WORK/'offer.json').read_text())
            assert initial['generation']==1
            current=load_bundle(initial,sources,cases,event)
            warm_started=time.monotonic_ns()
            with (WORK/'warmup.jsonl').open('x') as warm:
                for ordinal in calibration:
                    row=call(current['query'],truth['queries'][ordinal],cases[ordinal],ordinal)
                    append(warm,row)
                os.fsync(warm.fileno())
            warm_ended=time.monotonic_ns()
            current['activation_ns']=warm_ended
            publish(WORK/'CURRENT.json',{'generation':1,'manifest':current['manifest_path'],
                'manifest_sha256':current['manifest_sha256'],'bank':current['manifest']['bank'],
                'activation_ns':warm_ended},replace=False)
            event({'event':'activated','generation':1,'time_ns':warm_ended,
                'manifest_sha256':current['manifest_sha256'],'old_generation':None,
                'warmup_seconds':(warm_ended-warm_started)/1e9,'memory':limits()})
            publish(WORK/'reader-ack.json',{'generation':1,'activation_ns':warm_ended,
                'bank':current['manifest']['bank'],'closed_generation':None,'closed_bank':None,
                'manifest_sha256':current['manifest_sha256']},replace=False)
            publish(WORK/'reader-ready.json',{'pid':os.getpid(),'time_ns':warm_ended,'memory':limits()})
            def load_loop():
                wanted=2
                try:
                    while not stop.is_set():
                        command=json.loads((WORK/'offer.json').read_text())
                        if command['generation']>=wanted:
                            assert command['generation']==wanted, 'A generation was skipped before loading'
                            bundle=load_bundle(command,sources,cases,event)
                            while not stop.is_set():
                                try:ready.put(bundle,timeout=.1);break
                                except queue.Full:continue
                            else:close_bundle(bundle);return
                            wanted+=1
                        else:time.sleep(.02)
                except BaseException as exc:
                    failures.append(repr(exc));stop.set()
                    event({'event':'loader_failed','time_ns':time.monotonic_ns(),'error':repr(exc),'traceback':traceback.format_exc()})
            loader=threading.Thread(target=load_loop,name='generation-loader',daemon=True);loader.start()
            sequence=0
            while True:
                if failures:raise RuntimeError(failures)
                gen=current['manifest']['generation'];counts.setdefault(gen,0)
                if counts[gen]>=64 and not ready.empty():
                    new=ready.get_nowait();old=current
                    assert new['manifest']['generation']==gen+1
                    activation=time.monotonic_ns()
                    publish(WORK/'CURRENT.json',{'generation':gen+1,'manifest':new['manifest_path'],
                        'manifest_sha256':new['manifest_sha256'],'bank':new['manifest']['bank'],
                        'activation_ns':activation},replace=True)
                    new['activation_ns']=activation;current=new
                    close_started=time.monotonic_ns();close_bundle(old);closed=time.monotonic_ns()
                    event({'event':'activated','generation':gen+1,'time_ns':activation,
                        'old_generation':gen,'old_bank_closed_ns':closed,
                        'old_bank_close_seconds':(closed-close_started)/1e9,
                        'manifest_sha256':current['manifest_sha256'],'memory':limits()})
                    publish(WORK/'reader-ack.json',{'generation':gen+1,'activation_ns':activation,
                        'bank':current['manifest']['bank'],'closed_generation':gen,
                        'closed_bank':old['manifest']['bank'],'closed_ns':closed,
                        'manifest_sha256':current['manifest_sha256']},replace=True)
                    gen+=1;counts.setdefault(gen,0)
                if (WORK/'STOP').exists() and gen==CONFIG['cycles']+1 and counts[gen]>=64:
                    break
                ordinal=validation[sequence%64]
                started=time.monotonic_ns()
                row=call(current['query'],truth['queries'][ordinal],cases[ordinal],ordinal)
                ended=time.monotonic_ns()
                expected=current['manifest']['native'];snapshot=row['stats']['snapshot']
                assert snapshot['count']==expected['total_count']
                assert snapshot['journal_bytes']==expected['journal_end']
                assert snapshot['deleted_count']==expected['deleted']
                gap=0 if last_response is None else (ended-last_response)/1e6
                max_response_gap=max(max_response_gap,gap)
                row.update(sequence=sequence,generation=gen,manifest_sha256=current['manifest_sha256'],
                    start_ns=started,end_ns=ended,response_gap_ms=gap,
                    generation_activation_ns=current['activation_ns'])
                append(raw,row,durable=(sequence%64==63));counts[gen]+=1;sequence+=1;last_response=ended
                if gen not in first_responses:
                    os.fsync(raw.fileno())
                    first_responses[gen]=ended
                    visible={'generation':gen,'time_ns':ended,'query_start_ns':started,
                        'manifest_sha256':current['manifest_sha256'],
                        'visible_insertions':current['manifest']['insertions'],
                        'visible_mutation_events':current['manifest']['mutation_events'],
                        'snapshot':snapshot,'sequence':sequence-1}
                    event({'event':'first_response',**visible})
                    publish(WORK/f'first-response-{gen:04d}.json',visible)
                    publish(WORK/'visible.json',visible,replace=(WORK/'visible.json').exists())
            os.fsync(raw.fileno())
            stop.set();loader.join(timeout=120)
            assert not loader.is_alive(), 'Loader failed to stop'
            assert ready.empty(), 'Unused generation remained open'
            closing=time.monotonic_ns();close_bundle(current);current=None
            publish(WORK/'reader-report.json',{'status':'complete','queries':sequence,
                'queries_by_generation':counts,'first_response_ns':first_responses,
                'maximum_inter_response_gap_ms':max_response_gap,
                'reader_close_start_ns':closing,'reader_close_end_ns':time.monotonic_ns(),
                'memory':limits()})
        finally:
            stop.set()
            if loader is not None:loader.join(timeout=120)
            if current is not None:close_bundle(current)
            while not ready.empty():close_bundle(ready.get_nowait())
            sources.close()

if __name__=='__main__':
    try:run()
    except BaseException as exc:
        publish(WORK/'reader-failed.json',{'error':repr(exc),'time_ns':time.monotonic_ns(),'traceback':traceback.format_exc()})
        raise
