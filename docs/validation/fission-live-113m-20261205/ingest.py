"""113M native search while adding real existing vectors to a private overlay.

New document N+i reuses source vector/metadata i, under a distinct native ID.
The immutable 113M corpus is never rewritten. Ingestion is paced to 1024/s to
exercise sustained overlap; that is an offered rate, not maximum throughput.
"""
import json
import os
from pathlib import Path
import threading
import time

import numpy as np
from measure import CONFIG, WORK, Sources, call, distribution, limits, open_index, workload, write


def run():
    output = WORK/'ingestion'
    output.mkdir(exist_ok=False)
    choice = json.loads((WORK/'choice-before-validation.json').read_text())
    truth,cases = workload()
    selected = list(map(int,np.flatnonzero(truth['splits'] == 'validation')))
    assert len(selected) == 64
    target = CONFIG['initial_plan']['live_insertions']
    assert target == 131072 and target%256 == 0
    limits()
    started = time.monotonic()
    failed,receipts = [],[]
    done = threading.Event()
    begin = threading.Event()
    sources = Sources()
    producer_times = {}
    rows = []
    try:
        with open_index() as index, index.context(nprobe=choice['chosen_probes'],rerank=choice['rerank'],
                threads=1,memory_bytes=1_000_000_000) as query:
            query.residual_io(direct=True)
            assert index.count == CONFIG['corpus_count'] and not index.deleted_count
            opening = time.monotonic()-started

            def producer():
                try:
                    begin.wait()
                    producer_times['started'] = time.monotonic()
                    with (output/'batches.jsonl').open('x') as ledger:
                        for first in range(0,target,256):
                            deadline = producer_times['started']+first/1024
                            delay = deadline-time.monotonic()
                            if delay > 0: done.wait(delay)
                            if done.is_set(): raise RuntimeError('Reader failed or stopped early')
                            vectors = sources.vectors(first,256)
                            metadata = sources.metadata(first,256)
                            before = time.perf_counter()
                            ids = index.insert_batch(vectors,metadata,
                                idempotency_keys=[f'113m-live-{i}' for i in range(first,first+256)],group_commit=True)
                            ack_ms = (time.perf_counter()-before)*1000
                            assert list(map(int,ids)) == list(range(CONFIG['corpus_count']+first,CONFIG['corpus_count']+first+256))
                            state = index.stats()
                            ledger.write(json.dumps({'operation':'insert_batch','source_first':first,'count':256,
                                'ids_first':int(ids[0]),'ack_ms':ack_ms,'ack_monotonic':time.monotonic(),
                                'journal_bytes':state['journal_bytes'],'allocated_count':state['allocated_count']})+'\n')
                            ledger.flush()
                            receipts.append(ack_ms)
                            if (first+256)%4096 == 0:
                                os.fsync(ledger.fileno())
                                write(output/'progress.json',{'inserted':first+256,'queries':len(rows),'memory':limits()})
                        os.fsync(ledger.fileno())
                    producer_times['finished'] = time.monotonic()
                except BaseException as exc:
                    failed.append(repr(exc))
                finally:
                    done.set()

            writer = threading.Thread(target=producer,name='113m-ingestion')
            writer.start()
            begin.set()
            try:
                with (output/'queries.jsonl').open('x') as raw:
                    i = 0
                    while not done.is_set() or i < 256 or i%64:
                        if failed: raise RuntimeError(failed)
                        ordinal = selected[i%64]
                        concurrent = not done.is_set()
                        row = call(query,truth['queries'][ordinal],cases[ordinal],ordinal)
                        snapshot = row['stats']['snapshot']
                        assert CONFIG['corpus_count'] <= snapshot['count'] <= CONFIG['corpus_count']+target
                        assert (snapshot['count']-CONFIG['corpus_count'])%256 == 0
                        assert snapshot['filter_cardinality'] > 4096
                        row.update(writer_active_at_start=concurrent,repeat=i//64,sequence=i)
                        raw.write(json.dumps(row,allow_nan=False)+'\n');raw.flush()
                        rows.append(row)
                        i += 1
                    os.fsync(raw.fileno())
            finally:
                done.set();writer.join(timeout=120)
                assert not writer.is_alive()
            assert not failed and len(receipts) == target//256
            assert sum(row['writer_active_at_start'] for row in rows) >= 64
            before = time.monotonic()
            index.flush_fission()
            drain = time.monotonic()-before
            final_stats = index.stats()
            assert index.count == CONFIG['corpus_count']+target
            assert not index.deleted_count
            assert final_stats['fission']['pending_cells'] == final_stats['fission']['preparing'] == 0
    finally:
        sources.close()
    concurrent = [row for row in rows if row['writer_active_at_start']]
    tail = [row for row in rows if not row['writer_active_at_start']]
    report = {'status':'complete','phase':'ingestion','frozen_base_count':CONFIG['corpus_count'],
              'inserted':target,'vector_source':'existing base rows [0,131072), each inserted under a new ID',
              'metadata_source':'existing full-corpus category/date/presence raw columns',
              'offered_vectors_per_second':1024,'batch_size':256,'opening_seconds':opening,
              'ingestion_seconds':producer_times['finished']-producer_times['started'],
              'search_during_ingestion':distribution([row['total_ms'] for row in concurrent]),
              'search_after_ingestion_tail':distribution([row['total_ms'] for row in tail]) if tail else None,
              'batch_ack':distribution(receipts),'drain_seconds_outside_search':drain,
              'choice':{'nprobe':choice['chosen_probes'],'rerank':choice['rerank']},'final_stats':final_stats,
              'memory':limits(),'recall_status':'pending independent snapshot oracle audit',
              'cache_regime':'retained, no explicit eviction, buffered base rerank and direct residual IO',
              'measurement_boundary':'Python search call including predicate compilation/native filter/locks; source loading and audit excluded'}
    write(output/'report.json',report)
    print(json.dumps(report),flush=True)


if __name__ == '__main__':
    try:
        run()
    except BaseException as exc:
        write(WORK/'ingestion-failed.json',{'error':repr(exc),'memory':limits()})
        raise
