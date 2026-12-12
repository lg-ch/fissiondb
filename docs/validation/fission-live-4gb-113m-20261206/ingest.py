"""Unpaced native 113M ingestion with a concurrent frozen semantic/filter panel.

Each 4GB comparison run starts from its own empty overlay. Frozen vectors are reused by
reading source rows [0,65536), assigning new IDs. The first run uses graph-only and the second graph plus an exact frozen filter mask. Final split drain is immediate.
"""
import json
import os
import threading
import time
import numpy as np
from measure import CONFIG,WORK,Sources,call,distribution,limits,open_index,workload,write
from routing import stats as route_stats, difference


def run():
    output=WORK/'ingestion';output.mkdir(exist_ok=False)
    choice=json.loads((WORK/'choice-before-validation.json').read_text())
    truth,cases=workload()
    selected=list(map(int,np.flatnonzero(truth['splits']=='validation')))
    target=CONFIG['initial_plan']['live_insertions']
    assert len(selected)==64 and target==65536 and target%256==0
    assert CONFIG['query_context_memory_bytes']==1_000_000_000 and CONFIG['memory_max']==4_000_000_000
    assert choice['chosen_probes']==12288 and choice['rerank']==400
    limits();failed=[];receipts=[];rows=[];producer_times={}
    done=threading.Event();writes_done=threading.Event();begin=threading.Event();reader_entered=threading.Event()
    sources=Sources()
    try:
        with open_index() as index:
            opening=index._experiment_open_seconds
            preparation=index._experiment_routing_prepare
            before_routing=route_stats(index)
            assert index.count==CONFIG['corpus_count'] and not index.deleted_count
            with index.context(nprobe=12288,rerank=400,threads=1,memory_bytes=1_000_000_000) as query:
                query.residual_io(direct=True)
                calibration=list(map(int,np.flatnonzero(truth['splits']=='calibration')))
                assert len(calibration)==16
                warmup_started=time.monotonic()
                with (output/'warmup.jsonl').open('x') as warm:
                    for ordinal in calibration:
                        row=call(query,truth['queries'][ordinal],cases[ordinal],ordinal)
                        assert row['stats']['snapshot']['count']==CONFIG['corpus_count']
                        warm.write(json.dumps(row,allow_nan=False)+'\n')
                    warm.flush();os.fsync(warm.fileno())
                warmup_seconds=time.monotonic()-warmup_started
                mask_stats_after_warmup=row['frozen_filter_mask_stats']
                def producer():
                    try:
                        begin.wait();assert reader_entered.wait(60)
                        producer_times['started']=time.monotonic()
                        with (output/'batches.jsonl').open('x') as ledger:
                            for first in range(0,target,256):
                                if done.is_set():raise RuntimeError('Reader failed or stopped early')
                                source_before=time.perf_counter()
                                vectors=sources.vectors(first,256);metadata=sources.metadata(first,256)
                                source_ms=(time.perf_counter()-source_before)*1000
                                before=time.perf_counter();start_monotonic=time.monotonic()
                                ids=index.insert_batch(vectors,metadata,
                                    idempotency_keys=[f'113m-live-{i}' for i in range(first,first+256)],group_commit=True)
                                ack_monotonic=time.monotonic();ack_ms=(time.perf_counter()-before)*1000
                                assert list(map(int,ids))==list(range(CONFIG['corpus_count']+first,CONFIG['corpus_count']+first+256))
                                state=index.stats()
                                ledger.write(json.dumps({'operation':'insert_batch','source_first':first,'count':256,
                                    'ids_first':int(ids[0]),'ack_ms':ack_ms,'ack_monotonic':ack_monotonic,
                                    'start_monotonic':start_monotonic,'source_ms':source_ms,
                                    'journal_bytes':state['journal_bytes'],'allocated_count':state['allocated_count'],
                                    'routing_cumulative':route_stats(index)})+'\n');ledger.flush()
                                receipts.append(ack_ms)
                                if (first+256)%4096==0:
                                    os.fsync(ledger.fileno())
                                    write(output/'progress.json',{'inserted':first+256,'queries':len(rows),'memory':limits()})
                            os.fsync(ledger.fileno())
                        producer_times['last_ack']=ack_monotonic
                        producer_times['finished']=time.monotonic()
                        writes_done.set()
                        # Drain now, while queries continue; do not hide work in the query tail.
                        producer_times['drain_started']=time.monotonic()
                        index.flush_fission()
                        producer_times['drain_finished']=time.monotonic()
                    except BaseException as exc:failed.append(repr(exc))
                    finally:writes_done.set();done.set()
                writer=threading.Thread(target=producer,name='frozen-routing-ingestion')
                writer.start();begin.set()
                try:
                    with (output/'queries.jsonl').open('x') as raw:
                        i=0
                        while not done.is_set() or i<CONFIG['minimum_total_queries'] or i%64:
                            if failed:raise RuntimeError(failed)
                            ordinal=selected[i%64];concurrent=not writes_done.is_set()
                            start=time.monotonic();reader_entered.set()
                            row=call(query,truth['queries'][ordinal],cases[ordinal],ordinal)
                            snapshot=row['stats']['snapshot']
                            assert CONFIG['corpus_count']<=snapshot['count']<=CONFIG['corpus_count']+target
                            assert (snapshot['count']-CONFIG['corpus_count'])%256==0
                            assert snapshot['filter_cardinality']>4096
                            row.update(writer_active_at_start=concurrent,repeat=i//64,sequence=i,
                                start_monotonic=start,end_monotonic=time.monotonic())
                            raw.write(json.dumps(row,allow_nan=False)+'\n');raw.flush();rows.append(row);i+=1
                        os.fsync(raw.fileno())
                finally:
                    done.set();writer.join(timeout=120)
                    assert not writer.is_alive()
                assert not failed and len(receipts)==target//256
                final_stats=index.stats();after_routing=route_stats(index)
                assert index.count==CONFIG['corpus_count']+target and not index.deleted_count
                assert final_stats['fission']['pending_cells']==final_stats['fission']['preparing']==0
    finally:sources.close()
    concurrent=[row for row in rows if row['writer_active_at_start']]
    tail=[row for row in rows if not row['writer_active_at_start']]
    overlap=[row for row in rows if row['start_monotonic']<producer_times['last_ack'] and row['end_monotonic']>producer_times['started']]
    assert concurrent and overlap
    seconds=producer_times['finished']-producer_times['started']
    with_drain=producer_times['drain_finished']-producer_times['started']
    routed=difference(after_routing,before_routing)
    assert routed['rows']==target and routed['calls']==target//256
    assert routed['graph_rows']==(target if CONFIG['routing']['ef'] else 0)
    assert routed['scan_rows']==(0 if CONFIG['routing']['ef'] else target)
    report={'status':'complete','phase':'ingestion','run':CONFIG['run_name'],'mode':CONFIG['mode'],
        'frozen_base_count':CONFIG['corpus_count'],'inserted':target,
        'vector_source':f'existing base rows [0,{target}), each inserted under a new ID',
        'offered_vectors_per_second':None,'pacing':'none; producer runs as fast as ACK permits','batch_size':256,
        'opening_seconds':opening,'warmup_seconds_outside_measurement':warmup_seconds,'warmup_calibration_queries':16,'routing_preparation':preparation,'routing_ingestion_delta':routed,
        'routing_final':after_routing,'producer_times':producer_times,
        'exact_filter_mask_enabled':CONFIG['exact_filter_mask'],'mask_stats_after_warmup':mask_stats_after_warmup,
        'mask_stats_final':rows[-1]['frozen_filter_mask_stats'],'query_context_memory_bytes':CONFIG['query_context_memory_bytes'],
        'ingestion_seconds':seconds,'vectors_per_second':target/seconds,
        'ingestion_including_immediate_split_drain_seconds':with_drain,'vectors_per_second_including_split_drain':target/with_drain,
        'drain_seconds':producer_times['drain_finished']-producer_times['drain_started'],
        'batch_ack':distribution(receipts),'search_during_ingestion':distribution([row['total_ms'] for row in concurrent]),
        'queries_overlapping_actual_write_interval':len(overlap),
        'search_overlapping_actual_write_interval':distribution([row['total_ms'] for row in overlap]),
        'distinct_validation_queries_during_ingestion':len({row['ordinal'] for row in concurrent}),
        'search_after_ingestion_tail':distribution([row['total_ms'] for row in tail]) if tail else None,
        'choice':{'nprobe':12288,'rerank':400},'final_stats':final_stats,'memory':limits(),
        'recall_status':'pending independent snapshot oracle audit',
        'cache_regime':'retained during runtime; pre-service eviction is separately recorded',
        'measurement_boundary':'Python search includes predicates, native filter, search, locks; eager graph build, opening and oracle excluded'}
    write(output/'report.json',report);print(json.dumps(report),flush=True)

if __name__=='__main__':
    try:run()
    except BaseException as exc:
        write(WORK/'ingestion-failed.json',{'error':repr(exc),'memory':limits()})
        raise
