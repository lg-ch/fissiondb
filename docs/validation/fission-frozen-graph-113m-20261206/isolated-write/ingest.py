"""Optional write-only diagnostic. No query latency or recall claim is produced.

This reuses the exact graph profile, native binary and source prefix from ABBA,
but removes the reader. It diagnoses routing/append cost versus reader contention.
"""
import json
import os
from pathlib import Path
import sys
import time
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from measure import CONFIG,WORK,Sources,distribution,limits,open_index,write
from routing import stats as route_stats,difference


def run():
    assert CONFIG['diagnostic']=='write-only' and CONFIG['routing']['ef']>0
    target=CONFIG['initial_plan']['live_insertions']
    assert target==65536
    output=WORK/'ingestion';output.mkdir(exist_ok=False)
    limits();receipts=[];sources=Sources()
    try:
        with open_index() as index:
            opening=index._experiment_open_seconds;preparation=index._experiment_routing_prepare
            before_routing=route_stats(index)
            assert index.count==CONFIG['corpus_count'] and not index.deleted_count
            producer_times={'started':time.monotonic()}
            with (output/'batches.jsonl').open('x') as ledger:
                for first in range(0,target,256):
                    source_started=time.perf_counter()
                    vectors=sources.vectors(first,256);metadata=sources.metadata(first,256)
                    source_ms=(time.perf_counter()-source_started)*1000
                    start_monotonic=time.monotonic();before=time.perf_counter()
                    ids=index.insert_batch(vectors,metadata,
                        idempotency_keys=[f'113m-live-{i}' for i in range(first,first+256)],group_commit=True)
                    ack_monotonic=time.monotonic();ack_ms=(time.perf_counter()-before)*1000
                    assert list(map(int,ids))==list(range(CONFIG['corpus_count']+first,CONFIG['corpus_count']+first+256))
                    state=index.stats()
                    ledger.write(json.dumps({'operation':'insert_batch','source_first':first,'count':256,
                        'ids_first':int(ids[0]),'ack_ms':ack_ms,'ack_monotonic':ack_monotonic,
                        'start_monotonic':start_monotonic,'source_ms':source_ms,
                        'journal_bytes':state['journal_bytes'],'allocated_count':state['allocated_count'],
                        'routing_cumulative':route_stats(index)})+'\n');ledger.flush();receipts.append(ack_ms)
                    if (first+256)%4096==0:
                        os.fsync(ledger.fileno())
                        write(output/'progress.json',{'inserted':first+256,'memory':limits()})
                os.fsync(ledger.fileno())
            producer_times['last_ack']=ack_monotonic;producer_times['finished']=time.monotonic()
            producer_times['drain_started']=time.monotonic();index.flush_fission()
            producer_times['drain_finished']=time.monotonic()
            final_stats=index.stats();after_routing=route_stats(index)
            assert index.count==CONFIG['corpus_count']+target and not index.deleted_count
            assert final_stats['fission']['pending_cells']==final_stats['fission']['preparing']==0
    finally:sources.close()
    routed=difference(after_routing,before_routing)
    assert len(receipts)==target//256 and routed['calls']==target//256 and routed['rows']==target
    assert routed['graph_rows']==target and routed['scan_rows']==0
    seconds=producer_times['finished']-producer_times['started']
    with_drain=producer_times['drain_finished']-producer_times['started']
    report={'status':'complete','phase':'write_only_diagnostic','run':CONFIG['run_name'],'mode':'graph',
        'scope':'Separate optional no-reader diagnostic; cannot establish concurrent throughput, query latency or recall',
        'frozen_base_count':CONFIG['corpus_count'],'inserted':target,'batch_size':256,'pacing':'none',
        'vector_source':f'existing base rows [0,{target}), each inserted under a new ID',
        'opening_seconds':opening,'routing_preparation':preparation,'routing_ingestion_delta':routed,
        'routing_final':after_routing,'producer_times':producer_times,'ingestion_seconds':seconds,
        'vectors_per_second':target/seconds,'ingestion_including_immediate_split_drain_seconds':with_drain,
        'vectors_per_second_including_split_drain':target/with_drain,
        'drain_seconds':producer_times['drain_finished']-producer_times['drain_started'],
        'batch_ack':distribution(receipts),'final_stats':final_stats,'memory':limits(),
        'search_queries':0,'concurrent_search':False,'recall_measured':False,
        'query_latency_measured':False,'journal_integrity':'pending separate full journal audit',
        'cache_regime':'same source eviction requests before service; no query warmup because no reader'}
    write(output/'report.json',report);print(json.dumps(report),flush=True)

if __name__=='__main__':
    try:run()
    except BaseException as exc:
        write(WORK/'ingestion-failed.json',{'error':repr(exc),'memory':limits()})
        raise
