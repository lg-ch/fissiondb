#!/usr/bin/env python3
"""Bounded real-corpus live hybrid experiment; no implicit downloads or builds.

The immutable1M corpus remains read-only. A private SQLite clone holds a durable
bounded vector delta. Timed queries use native O_DIRECT cascade plus BMW and
metadata in one published snapshot. Final GT is recomputed after mutations.
"""
import os
os.environ.update(OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1')
import argparse
from dataclasses import asdict
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import sys
import threading
import time

import bench_hybrid as B
import bench_filtered as F
import filtered_truth as T
import measure_filtered as M

np = B.np
CASES = ('unfiltered', 'cat1', 'date1', 'date01', 'cat_and_date')
GROUP2, GROUP100, DATE = 'bench_group2', 'bench_group100', 'bench_published_at'
CPUS = dict(search=17, publication=18, ingestion=19)


def plain(value):
    if isinstance(value, dict):return {str(k):plain(v) for k,v in value.items()}
    if isinstance(value, (list,tuple)):return [plain(v) for v in value]
    if isinstance(value,np.ndarray):return value.tolist()
    if isinstance(value,np.generic):return value.item()
    return value


def distribution(values):
    values=list(values)
    return dict(B.distribution(values),p99=B.percentile(values,.99),maximum=max(values) if values else None,count=len(values))


def append(stream, row):
    stream.write(json.dumps(plain(row),allow_nan=False)+'\n');stream.flush()


def read_rows(path):
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line]


def io_all():
    return {key:int(value) for key,value in (line.split(':',1) for line in Path('/proc/self/io').read_text().splitlines())}


def load(plan):
    study=Path(plan['study'])
    prep, raw, cases, columns=T.load_inputs(study)
    panel=[dict(row,id=str(row['id']),query=row['text'],vector=np.ascontiguousarray(row['emb'],'f4')) for row in raw if row['split']==plan['split']]
    predicates={case['id']:{str(row['query_id']):row['where'] for row in case['queries']} for case in cases}
    return prep,panel,predicates,columns


def opened(plan, prep, library=None):
    text=B.ObservedText(Path(plan['database']),cache_bytes=B.CACHE_BYTES,readers=4,
        native_library=Path(plan['native_library']),ordered_fields=prep['ordered_fields'])
    study=Path(plan['study'])
    try:
        vector=B.ObservedCascade(Path(library or plan['cascade_library']),study/'cascade256-subset',study/'base.f16bin',
            expected_text_generation=prep['text_generation'],expected_documents=prep['documents'],
            columns={key:(v['native_path'],v['kind']) for key,v in prep['columns'].items()},
            category_maps={key:v['category_map'] for key,v in prep['columns'].items() if v['kind']=='category'},
            pages=prep['pages'],probes=24576,pool=16000,rerank=2000)
    except BaseException:text.close();raise
    return text,vector


def options(where):
    return dict(top_k=10,rank_window=100,lexical_window=100,rank_constant=60,where=where)


def algorithm_counts(vector):
    """Stable work/IO counters; elapsed time and allocation are reported separately."""
    keys=('stage1_reads','stage1_bytes','stage1_scored','stage2_reads','stage2_bytes','stage2_scored',
          'rerank_reads','rerank_bytes')
    result={key:vector[key] for key in keys}
    result['metadata']={key:vector['metadata'][key] for key in ('metadata_reads','metadata_bytes',
        'eligible_cells','matched_assignments','decoded_assignments')}
    return result


def empty_overlay_guard(empty, static_rows, maximum_ratio):
    """Fail early on gross regression; matched queries and unchanged budgets.

    This coarse guard is not a statistical latency SLA and never selects probes.
    Preserve every query, including the first cold query, in both medians.
    """
    if not math.isfinite(maximum_ratio) or maximum_ratio<=1:raise ValueError('Regression ratio must exceed one')
    result={}
    for case in sorted({row['case'] for row in empty}):
        subset=[row for row in empty if row['case']==case]
        control=[static_rows[case,row['query_id']]['ms'] for row in subset]
        measured=[row['ms'] for row in subset]
        baseline=distribution(control);candidate=distribution(measured)
        if not control or baseline['p50']<=0:raise ValueError('Positive matched baseline required')
        ratio=candidate['p50']/baseline['p50']
        result[case]=dict(queries=len(subset),static_ms=baseline,empty_live_ms=candidate,median_ratio=ratio,passed=ratio<=maximum_ratio)
    if not result:raise ValueError('At least one matched empty-overlay query required')
    return dict(verified=all(case['passed'] for case in result.values()),maximum_ratio=maximum_ratio,cases=result)


def search(live,vector,query,where,probes,**extra):
    vector.probes=probes
    before=B.io_bytes();start=time.perf_counter();started_monotonic=time.monotonic()
    ids,scores,stats=live.search(query['vector'],query['query'],**options(where))
    finished_monotonic=time.monotonic();elapsed=(time.perf_counter()-start)*1000
    raw=dict(query_id=query['id'],where=where,probes=probes,ids=ids,scores=scores,stats=stats,ms=elapsed,
             started_monotonic=started_monotonic,finished_monotonic=finished_monotonic,
             process_read_bytes_during_query=B.io_bytes()-before,resources=B.check_resources(),**extra)
    expected=B.rrf_reference(stats['lexical_ids'],stats['dense_ids'])
    if (ids,scores)!=expected:raise RuntimeError('Live RRF differs from returned branch rankings')
    return plain(raw)


def state_at(operations, sequence):
    state={}
    for op in operations:
        if op['receipt']['sequence']<=sequence:state[op['doc_id']]=op
    return state


def metadata_matches(where, metadata):
    """Independent literal predicate evaluator for the benchmark's3fields."""
    for field,condition in where.items():
        if field not in metadata:return False
        value=metadata[field]
        if not isinstance(condition,dict):
            mismatch=(value not in condition) if isinstance(condition,(list,tuple)) else value!=condition
            if mismatch:return False
        else:
            for op,bound in condition.items():
                if op=='eq' and value!=bound:return False
                if op=='in' and value not in bound:return False
                if op=='gte' and value<bound:return False
                if op=='gt' and value<=bound:return False
                if op=='lt' and value>=bound:return False
                if op=='lte' and value>bound:return False
                if op not in ('eq','in','gte','gt','lt','lte'):raise ValueError('Unsupported benchmark predicate')
    return True


def coherent(row,operations,columns,base_count):
    """Replay each result's OWN watermark, including IDs visible before newer ACKs."""
    latest=state_at(operations,row['stats']['visible_seq']);where=row['where']
    if row['stats']['text']['generation']!=row['stats']['generation']:
        raise ValueError('Lexical and merged results have different generations')
    if row['stats']['visible_seq']>row['stats']['accepted_seq']:
        raise ValueError('Visible sequence exceeds accepted journal')
    for ids in (row['ids'],row['stats']['lexical_ids'],row['stats']['dense_ids']):
        if len(ids)!=len(set(ids)):raise ValueError('Duplicate IDs in published query')
        for document in ids:
            if document in latest:
                op=latest[document]
                if op['kind']=='delete' or not metadata_matches(where,op['metadata']):
                    raise ValueError('Deleted/old-metadata document leaked across a published epoch')
            elif document>=base_count or not T.oracle_mask(where,columns,[document])[0]:
                raise ValueError('Unknown or metadata-ineligible immutable document')
    if row.get('canary_document') is not None:
        document=row['canary_document'];op=latest.get(document)
        expected=bool(op and op['kind']=='upsert' and row['query_text'] in op['text'] and metadata_matches(where,op['metadata']))
        if (document in row['stats']['lexical_ids'])!=expected:
            raise ValueError('Canary lexical state differs from its published watermark')
    return True


def workload_operation(ordinal,panel,predicates,base_ids,base_count):
    cycle,slot=divmod(ordinal,10);query=panel[cycle%len(panel)];qid=query['id']
    base=base_ids[cycle%len(base_ids)];new=base_count+cycle*4
    docs=(new,new+1,base,new+2,base,new,base,new+3,new+1,base)
    kind='delete' if slot in (4,8) or (slot==9 and cycle%2) else 'upsert'
    condition=predicates['date1'][qid][DATE]
    low,high=condition['gte'],condition['lt'];edge=(low,low-1,high,high-1)[(cycle+slot)%4]
    token='fissionlivecanary'+str(docs[slot])+'v'+str(ordinal)
    return dict(ordinal=ordinal,doc_id=int(docs[slot]),kind=kind,query_id=qid,
        vector_query_id=qid,text=query['query']+' '+token,
        canary_token=token,operation_id='livebench-'+str(ordinal),
        metadata={GROUP2:predicates['cat_and_date'][qid][GROUP2],
                  GROUP100:predicates['cat1'][qid][GROUP100],DATE:edge})


def schedules(phase):
    # The first pilot partial batch must reach the60s deadline without256items.
    if phase=='pilot':return [(65.0,3,195),(25.0,20,500)],0
    if phase=='validation':return [(300.0,20,5980)],20
    raise ValueError('Unknown live phase')


def baseline(plan, output):
    from bench_date_index import initial_eviction
    prep,panel,predicates,_=load(plan);rows=[]
    # Alternating2cases reduces order asymmetry; each complete variant opens cold.
    for variant,library in (('old',plan['old_cascade_library']),('candidate',plan['cascade_library'])):
        initial_eviction(Path(plan['study']),prep,Path(plan['database']))
        text,vector=opened(plan,prep,library)
        try:
            descriptors=B.direct_descriptors(Path(plan['study']))
            with (output/('baseline-'+variant+'.jsonl')).open('x') as stream:
                for case in ('unfiltered','date1'):
                    vector.probes=plan['selections'][case]['probes']
                    for query in panel:
                        start=time.perf_counter();ids,scores,stats=text.hybrid_search(vector,query['vector'],query['query'],**options(predicates[case][query['id']]))
                        elapsed=(time.perf_counter()-start)*1000
                        row=dict(variant=variant,case=case,query_id=query['id'],ids=ids,scores=scores,ms=elapsed,
                                 lexical_ids=text.observed[0],lexical_scores=text.observed[1],dense_ids=vector.observed[0],dense_scores=vector.observed[1],
                                 stats=stats,resources=B.check_resources())
                        row=plain(row)
                        append(stream,row);rows.append(row)
            B.exclusive(output/('baseline-'+variant+'.json'),dict(direct_descriptors=descriptors,resources=B.check_resources()))
        finally:vector.close();text.close()
    grouped={(r['variant'],r['case'],r['query_id']):r for r in rows}
    for case in ('unfiltered','date1'):
        for query in panel:
            a,b=(grouped[v,case,query['id']] for v in ('old','candidate'))
            for key in ('ids','scores','lexical_ids','lexical_scores','dense_ids','dense_scores'):
                if a[key]!=b[key]:raise RuntimeError('Empty-overlay native regression: '+key)
            if algorithm_counts(a['stats']['vector'])!=algorithm_counts(b['stats']['vector']):
                raise RuntimeError('Empty-overlay native IO/candidate regression')
    B.exclusive(output/'baseline.json',dict(verified=True,queries=len(rows),resources=B.check_resources(),
        latency={v:{c:distribution(r['ms'] for r in rows if r['variant']==v and r['case']==c) for c in ('unfiltered','date1')} for v in ('old','candidate')},
        note='One initial-evicted pass per variant; ordering and sample size do not support a tight latency confidence interval.'))


def live_run(plan, output):
    from fissiondb.live_hybrid import LiveHybridIndex
    prep,panel,predicates,columns=load(plan);by_id={q['id']:q for q in panel}
    ref=json.loads((Path(plan['study'])/'truth/reference.json').read_text())
    base_ids=list(dict.fromkeys(document for row in ref['queries'] if row['case']=='unfiltered' and row['query_id'] in by_id for document in row['dense']['ids'][:10]))
    if not base_ids:raise ValueError('No real nearest-neighbor base IDs available')
    start=time.perf_counter();text,vector=opened(plan,prep);opening=time.perf_counter()-start
    live=None;errors=[];operations=[];queries=[];samples=[];stop=threading.Event();lock=threading.Lock()
    stream_state={'phase':'main'}
    segments,tail=schedules(plan['phase']);report={}
    try:
        os.sched_setaffinity(0,{18})
        live=LiveHybridIndex(text,vector,refresh_interval=60,max_pending=4096,max_batch=256,
            max_delta_vectors=100000,max_shadow_assignments=4194304,start_worker=True)
        os.sched_setaffinity(0,{19});prepare_io=io_all();start=time.perf_counter();prepared=live.prepare_base();prepare_seconds=time.perf_counter()-start
        prepare_io={key:value-prepare_io[key] for key,value in io_all().items()}
        state=live.stats();tid=state['worker_native_id']
        if tid is None or os.sched_getaffinity(tid)!={18}:raise RuntimeError('Publication worker does not run on CPU18')
        descriptors=B.direct_descriptors(Path(plan['study']))
        # A coordinator owns this SQLite handle: compare the already-frozen static result.
        static_rows={(r['case'],r['query_id']):r for r in read_rows(output/'baseline-candidate.jsonl')}
        empty=[]
        with (output/'empty-overlay.jsonl').open('x') as emptyfile:
            for case in ('unfiltered','date1'):
                for query in panel[:8]:
                    row=search(live,vector,query,predicates[case][query['id']],plan['selections'][case]['probes'],case=case,stage='empty')
                    static=static_rows[case,query['id']]
                    for key in ('ids','scores'):
                        if row[key]!=static[key]:raise RuntimeError('Empty live overlay changes RRF')
                    for key in ('lexical_ids','lexical_scores','dense_ids','dense_scores'):
                        if row['stats'][key]!=static[key]:raise RuntimeError('Empty live overlay changes '+key)
                    if algorithm_counts(row['stats']['vector'])!=algorithm_counts(static['stats']['vector']):
                        raise RuntimeError('Empty live overlay changes IO/candidate counters')
                    append(emptyfile,row);empty.append(row)
        guard=empty_overlay_guard(empty,static_rows,plan['empty_overlay_maximum_median_ratio'])
        B.exclusive(output/'empty-overlay-guard.json',guard)
        if not guard['verified']:raise RuntimeError('Empty live overlay exceeds3x matched static median; workload not started')
        begin=time.monotonic();report.update(open_seconds=opening,prepare_base_seconds=prepare_seconds,prepare_base_created=prepared,
            workload_started_monotonic=begin,
            prepare_base_io=prepare_io,after_prepare_resources=B.check_resources(),
            initial_state=state,empty_overlay_queries=len(empty),empty_overlay_exact=True,empty_overlay_latency_guard=guard,
            direct_descriptors=descriptors,metadata_columns=F.metadata_info(vector))
        with (output/'operations.jsonl').open('x') as opfile,(output/'queries.jsonl').open('x') as qfile,(output/'samples.jsonl').open('x') as samplefile:
            def submit(ordinal):
                op=workload_operation(ordinal,panel,predicates,base_ids,prep['documents']);q=by_id[op['query_id']]
                if op['kind']=='upsert':
                    op['expected_vector_sha256']=hashlib.sha256(vector.normalize_vector_f16(q['vector'])).hexdigest()
                else:
                    with lock:
                        previous=next((value for value in reversed(operations) if value['doc_id']==op['doc_id'] and value['kind']=='upsert'),None)
                    if previous:op['canary_token']=previous['canary_token']
                t=time.perf_counter();receipt=(live.submit_delete(op['doc_id'],operation_id=op['operation_id']) if op['kind']=='delete' else
                    live.submit_upsert(op['doc_id'],op['text'],q['vector'],op['metadata'],operation_id=op['operation_id']))
                op.update(receipt=asdict(receipt),submit_ms=(time.perf_counter()-t)*1000,ack_monotonic=time.monotonic(),ack_unix=time.time())
                with lock:operations.append(op);append(opfile,op)
            def producer():
                os.sched_setaffinity(0,{19})
                try:
                    ordinal=0
                    for duration,rate,count in segments:
                        segment=time.monotonic();next_at=segment
                        for _ in range(count):
                            if stop.is_set():return
                            stop.wait(max(0,next_at-time.monotonic()));submit(ordinal);ordinal+=1
                            next_at=max(next_at+1/rate,time.monotonic())
                        stop.wait(max(0,segment+duration-time.monotonic()))
                    with lock:stream_state['phase']='drain-main'
                    if not live.wait_visible(operations[-1]['receipt']['sequence'],timeout=180):raise TimeoutError('Main stream not visible')
                    # Fresh incomplete batch alone must be published by the actual timer.
                    with lock:stream_state['phase']='tail'
                    for _ in range(tail):submit(ordinal);ordinal+=1;stop.wait(.05)
                    with lock:stream_state['phase']='drain-tail'
                    if not live.wait_visible(operations[-1]['receipt']['sequence'],timeout=180):raise TimeoutError('Tail batch timer did not publish')
                except BaseException as exc:errors.append(repr(exc))
                finally:stop.set()
            def consumer():
                os.sched_setaffinity(0,{17});ordinal=0
                try:
                    while not stop.is_set():
                        case=CASES[ordinal%len(CASES)];query=panel[(ordinal//len(CASES))%len(panel)]
                        with lock:phase=stream_state['phase']
                        where=predicates[case][query['id']];extra=dict(case=case,stage='concurrent',ordinal=ordinal,ingestion_phase=phase)
                        if ordinal%8==7:
                            with lock:op=operations[-1] if operations else None
                            if op:
                                query=dict(by_id[op['query_id']],query=op['canary_token']);where={}
                                extra.update(case='canary',canary_document=op['doc_id'],query_text=op['canary_token'])
                        row=search(live,vector,query,where,plan['selections'][case]['probes'],**extra)
                        append(qfile,row);queries.append(row);ordinal+=1
                except BaseException as exc:errors.append(repr(exc));stop.set()
            producer_thread=threading.Thread(target=producer,name='live-ingest');consumer_thread=threading.Thread(target=consumer,name='live-search')
            producer_thread.start();consumer_thread.start()
            while not stop.wait(.1):
                observed=live.stats()
                row=dict(at_monotonic=time.monotonic(),at_unix=time.time(),elapsed_seconds=time.monotonic()-begin,
                         state=observed,resources=B.check_resources(),io=io_all())
                append(samplefile,row);samples.append(row)
                if row['state']['error']:errors.append(str(row['state']['error']));stop.set()
            producer_thread.join();consumer_thread.join()
            observed=live.stats()
            last=dict(at_monotonic=time.monotonic(),at_unix=time.time(),elapsed_seconds=time.monotonic()-begin,state=observed,resources=B.check_resources())
            append(samplefile,last);samples.append(last)
        if errors:raise RuntimeError(errors)
        final=live.stats()
        if final['pending'] or final['accepted_seq']!=final['visible_seq']:raise RuntimeError('Unpublished acknowledged operations at completion')
        expected=sum(segment[2] for segment in segments)+tail
        if len(operations)!=expected:raise RuntimeError('Finite operation stream incomplete')
        for row in queries:coherent(row,operations,columns,prep['documents'])
        # Every observed visible generation must correspond to one watermark.
        epochs={}
        for row in queries:
            generation,sequence=(row['stats'][key] for key in ('generation','visible_seq'))
            if generation in epochs and epochs[generation]!=sequence:raise RuntimeError('Generation has mixed watermarks')
            epochs[generation]=sequence
        freshness=[]
        for op in operations:
            sample=next(s for s in samples if s['state']['visible_seq']>=op['receipt']['sequence'])
            freshness.append(max(0,sample['at_monotonic']-op['ack_monotonic']))
        report.update(verified=True,final_state=final,operations=len(operations),queries=len(queries),duration_seconds=time.monotonic()-begin,
            submission_seconds=operations[-1]['ack_monotonic']-operations[0]['ack_monotonic'],
            maximum_pending=max(s['state']['pending'] for s in samples),
            submit_ms=distribution(o['submit_ms'] for o in operations),ack_to_visible_upper_bound_seconds=distribution(freshness),
            freshness_over_60s=sum(value>60 for value in freshness),freshness_over_300s=sum(value>300 for value in freshness),
            observation_interval_seconds=.1,epochs=epochs,all_snapshot_metadata_and_canaries_exact=True,
            latency_ms={case:distribution(r['ms'] for r in queries if r['case']==case) for case in (*CASES,'canary')},
            latency_by_ingestion_phase={phase:{case:distribution(r['ms'] for r in queries if r['case']==case and r['ingestion_phase']==phase)
                for case in (*CASES,'canary')} for phase in ('main','drain-main','tail','drain-tail')},
            peak_resources=B.check_resources(),affinity=CPUS,
            note='Concurrent results have snapshot/coherence checks, not recall against stale pre-mutation GT. Final quality is recomputed offline.')
        B.exclusive(output/'live.json',report)
    finally:
        stop.set()
        if live is not None:live.close()
        vector.close();text.close()


def merged_top(ids,scores,new_ids,new_scores,k=100):
    ids=np.concatenate((ids,new_ids));scores=np.concatenate((scores,new_scores))
    if len(ids)>k:
        threshold=np.partition(scores,len(scores)-k)[len(scores)-k]
        selected=np.flatnonzero(scores>=threshold);ids,scores=ids[selected],scores[selected]
    order=np.lexsort((ids,-scores))[:k]
    return ids[order],scores[order]


def unit_rows(rows, *, row_epsilon=0.0):
    """Independent stable cosine normalization, preserving bounded block memory.

    Norms accumulate in float64; dots use float32. Native uses float32 sequential
    norms, so final scores use the explicit tolerance recorded in the frozen plan.
    The base rerank adds1e-9 to each row's norm; zero rows thus remain zero.
    """
    out=np.asarray(rows,dtype=np.float32).copy()
    if out.ndim!=2 or not np.isfinite(out).all():raise ValueError('Finite two-dimensional rows required')
    norms=np.sqrt(np.einsum('ij,ij->i',out,out,dtype=np.float64))+row_epsilon
    if np.any(norms<=0):raise ValueError('Zero query norm is invalid')
    np.divide(out,norms[:,None],out=out,casting='unsafe')
    return out


def oracle(plan,output):
    """One exhaustive CPU scan;320 exact filtered top100s, bounded4096-row blocks."""
    prep,panel,predicates,columns=load(plan);operations=read_rows(output/'operations.jsonl')
    live=json.loads((output/'live.json').read_text());sequence=live['final_state']['visible_seq'];latest=state_at(operations,sequence)
    c=sqlite3.connect(Path(plan['database']).as_uri()+'?mode=ro',uri=True,isolation_level=None)
    c.execute('PRAGMA cache_size=-32768');c.execute('PRAGMA mmap_size=0');c.execute('PRAGMA temp_store=FILE')
    try:
        c.execute('BEGIN')
        if c.execute('SELECT visible_seq FROM live_state WHERE id=1').fetchone()[0]!=sequence:raise RuntimeError('Oracle snapshot moved')
        delta=c.execute('SELECT doc_id,vector FROM live_vectors ORDER BY doc_id').fetchall()
        expected=sorted(doc for doc,op in latest.items() if op['kind']=='upsert')
        if [row[0] for row in delta]!=expected:raise RuntimeError('Published delta differs from accepted operation replay')
        for document,packed in delta:
            if hashlib.sha256(packed).hexdigest()!=latest[document]['expected_vector_sha256']:
                raise RuntimeError('Published vector payload differs from submitted document association')
        for document,op in latest.items():
            body=c.execute('SELECT body FROM documents WHERE id=?',(document,)).fetchone()
            keys=[row[0] for row in c.execute('SELECT key FROM metadata WHERE doc_id=? ORDER BY key',(document,))]
            ordered=list(c.execute('SELECT field,key FROM ordered_values WHERE doc_id=? ORDER BY field',(document,)))
            if op['kind']=='delete':
                if body is not None or keys or ordered:raise RuntimeError('Deleted document payload survived publication')
            else:
                expected_keys=sorted([value for field in (GROUP2,GROUP100) for value in (field+':*',field+'='+op['metadata'][field])])
                date_key=(op['metadata'][DATE]+(1<<63)).to_bytes(8,'big')
                if body!=(op['text'],) or keys!=expected_keys or ordered!=[(DATE,date_key)]:
                    raise RuntimeError('Published body/category/date differs from submitted document association')
        delta_ids=np.array(expected,dtype=np.int64)
        delta_vec=np.asarray([np.frombuffer(row[1],dtype='<f2') for row in delta],dtype=np.float32).reshape(-1,1024)
        delta_vec=unit_rows(delta_vec,row_epsilon=1e-9)
        tasks=[(case,q,predicates[case][q['id']]) for case in CASES for q in panel]
        best=[(np.empty(0,dtype=np.int64),np.empty(0,dtype=np.float32)) for _ in tasks]
        matrix=unit_rows(np.stack([q['vector'] for q in panel]))
        count=prep['documents'];start=time.perf_counter()
        fd=os.open(Path(plan['study'])/'base.f16bin',os.O_RDONLY)
        try:
            for lo in range(0,count,4096):
                n=min(4096,count-lo);blob=os.pread(fd,n*2048,8+lo*2048)
                if len(blob)!=n*2048:raise EOFError('Short exactGT base read')
                vec=unit_rows(np.frombuffer(blob,dtype='<f2').reshape(n,1024),row_epsilon=1e-9);scores=matrix@vec.T
                ids=np.arange(lo,lo+n,dtype=np.int64);unmodified=np.array([int(doc) not in latest for doc in ids])
                for ti,(case,q,where) in enumerate(tasks):
                    eligible=T.oracle_mask(where,columns,ids)&unmodified;best[ti]=merged_top(*best[ti],ids[eligible],scores[ti%len(panel),eligible])
                os.posix_fadvise(fd,8+lo*2048,n*2048,os.POSIX_FADV_DONTNEED)
                if lo//4096%16==0:B.save(output/'oracle-progress.json',dict(scanned=lo+n,total=count,resources=B.check_resources()))
        finally:os.close(fd)
        delta_scores=matrix@delta_vec.T if len(delta) else np.empty((len(panel),0),dtype='f4')
        rows=[]
        with (output/'oracle.jsonl').open('x') as stream:
            for ti,(case,q,where) in enumerate(tasks):
                mask=np.array([metadata_matches(where,latest[int(doc)]['metadata']) for doc in delta_ids],dtype=bool)
                ids,scores=merged_top(*best[ti],delta_ids[mask],delta_scores[ti%len(panel),mask])
                c.execute('DROP TABLE IF EXISTS temp.allowed');c.execute('CREATE TEMP TABLE allowed(id INTEGER PRIMARY KEY)')
                if where:
                    eligible=np.flatnonzero(T.oracle_mask(where,columns));eligible=[int(doc) for doc in eligible if int(doc) not in latest]
                    eligible.extend(int(doc) for doc in delta_ids[mask])
                    c.executemany('INSERT INTO temp.allowed VALUES (?)',((doc,) for doc in eligible))
                expression=T._match(q['query'],'any');sql=T.RawFilteredFTS.sql('allowed' if where else None)
                lexical=[] if not expression else c.execute(sql,(expression,100)).fetchall()
                lexids=[r[0] for r in lexical];rrf=B.rrf_reference(lexids,ids.tolist())
                row=dict(case=case,query_id=q['id'],where=where,visible_seq=sequence,dense_ids=ids.tolist(),dense_scores=scores.tolist(),
                         lexical_ids=lexids,lexical_scores=[r[1] for r in lexical],ids=rrf[0],scores=rrf[1])
                append(stream,row);rows.append(row)
        if c.execute('SELECT visible_seq FROM live_state WHERE id=1').fetchone()[0]!=sequence:
            raise RuntimeError('Exhaustive oracle epoch changed')
        B.exclusive(output/'oracle.json',dict(verified=True,queries=len(rows),base_scanned=count,delta_vectors=len(delta),
            submitted_payloads_verified=True,modified_documents=len(latest),
            visible_seq=sequence,seconds=time.perf_counter()-start,resources=B.check_resources(),
            metric='cosine-normalized-stored-f16',row_norm_accumulator='float64',dot_accumulator='float32',
            note='CPU exhaustive cosine normalizes queries and stored f16 base/delta rows independently; global FTS5 BM25 filtered before top100; GT rebuilt after mutations.'))
    finally:c.close()


def final_queries(plan,output):
    from fissiondb.live_hybrid import LiveHybridIndex
    prep,panel,predicates,columns=load(plan);reference={(r['case'],r['query_id']):r for r in read_rows(output/'oracle.jsonl')}
    operations=read_rows(output/'operations.jsonl');rounds=[];common_dense_errors=[]
    for repeat in range(2):
        text,vector=opened(plan,prep);live=LiveHybridIndex(text,vector,start_worker=False,refresh_interval=60,
            max_pending=4096,max_batch=256,max_delta_vectors=100000,max_shadow_assignments=4194304)
        try:
            if live.prepare_base():raise RuntimeError('Reopening rebuilt prepared assignment map')
            if live.stats()['pending']:raise RuntimeError('Final query started with unpublished operations')
            rows=[]
            with (output/('final-'+str(repeat)+'.jsonl')).open('x') as stream:
                for case in CASES:
                    for q in panel:
                        row=search(live,vector,q,predicates[case][q['id']],plan['selections'][case]['probes'],case=case,stage='final',repeat=repeat)
                        coherent(row,operations,columns,prep['documents']);truth=reference[case,q['id']]
                        if row['stats']['visible_seq']!=truth['visible_seq']:raise RuntimeError('FinalGT epoch mismatch')
                        if row['stats']['lexical_ids']!=truth['lexical_ids']:raise RuntimeError('Final lexical IDs differ from exhaustive FTS5')
                        if not np.allclose(row['stats']['lexical_scores'],truth['lexical_scores'],rtol=1e-12,atol=1e-12):raise RuntimeError('Final BM25 scores differ')
                        dense_scores=dict(zip(truth['dense_ids'],truth['dense_scores']))
                        errors=[abs(float(score)-dense_scores[doc]) for doc,score in zip(row['stats']['dense_ids'],row['stats']['dense_scores']) if doc in dense_scores]
                        common_dense_errors.extend(errors)
                        if errors and max(errors)>plan['oracle_score_absolute_tolerance']:
                            raise RuntimeError('Native/independent cosine score difference exceeds declared float32 tolerance')
                        row.update(rrf_recall_at_10=B.recall(row['ids'],truth['ids']),dense_recall_at_10=B.recall(row['stats']['dense_ids'][:10],truth['dense_ids'][:10]))
                        append(stream,row);rows.append(row)
            rounds.append(rows)
        finally:live.close();vector.close();text.close()
    for a,b in zip(*rounds):
        for key in ('ids','scores'):
            if a[key]!=b[key]:raise RuntimeError('Final results changed after reopen')
        for key in ('dense_ids','dense_scores','lexical_ids','lexical_scores','visible_seq','generation'):
            if a['stats'][key]!=b['stats'][key]:raise RuntimeError('Final branch snapshot changed after reopen')
    B.exclusive(output/'final.json',dict(verified=True,reopen_exact=True,queries=sum(map(len,rounds)),resources=B.check_resources(),
        common_dense_score_absolute_error=distribution(common_dense_errors),oracle_metric=plan['oracle_metric'],
        results={case:{'latency_ms':distribution(r['ms'] for r in rounds[0] if r['case']==case),
                       'rrf_recall_at_10':distribution(r['rrf_recall_at_10'] for r in rounds[0] if r['case']==case),
                       'dense_recall_at_10':distribution(r['dense_recall_at_10'] for r in rounds[0] if r['case']==case)} for case in CASES}))


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--plan',type=Path,required=True)
    parser.add_argument('--stage',choices=('baseline','live','oracle','final'),required=True);args=parser.parse_args()
    plan=json.loads(args.plan.read_text());output=Path(plan['output']);B.check_resources()
    for path,expected in plan['immutable_sources'].items():
        if B.identity(path)!=expected:raise RuntimeError('Immutable source changed: '+path)
    for path,expected in plan['frozen_sha256'].items():
        if B.digest(path)!=expected:raise RuntimeError('Frozen source/library changed: '+path)
    os.sched_setaffinity(0,{19} if args.stage=='live' else {17})
    try:
        from bench_date_index import initial_eviction
        prep=json.loads((Path(plan['study'])/'report.json').read_text())
        eviction=initial_eviction(Path(plan['study']),prep,Path(plan['database']))
        for suffix in ('-wal','-shm'):
            path=Path(plan['database']+suffix)
            if path.exists():
                fd=os.open(path,os.O_RDONLY)
                try:os.posix_fadvise(fd,0,0,os.POSIX_FADV_DONTNEED)
                finally:os.close(fd)
        B.exclusive(output/(args.stage+'-start.json'),dict(initial_eviction_seconds=eviction,
            resources=B.check_resources(),database_identity=B.identity(plan['database']),io=io_all()))
        {'baseline':baseline,'live':live_run,'oracle':oracle,'final':final_queries}[args.stage](plan,output)
        B.unchanged(plan['immutable_sources']);B.check_resources()
        B.exclusive(output/(args.stage+'-finish.json'),dict(resources=B.check_resources(),io=io_all(),
            database_identity=B.identity(plan['database']),
            database_files={str(path):path.stat().st_size for path in (Path(plan['database']+suffix) for suffix in ('','-wal','-shm')) if path.exists()}))
    except BaseException as error:
        B.save(output/('failure-'+args.stage+'.json'),dict(error=repr(error),resources=B.resources()));raise

if __name__=='__main__':main()
