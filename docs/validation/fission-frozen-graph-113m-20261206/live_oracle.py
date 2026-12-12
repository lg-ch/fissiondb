"""Extend exact frozen top100 with EVERY eligible live row, per query snapshot.

No frozen document has been mutated in the ingestion phase. Reusing the exact
top100 therefore gives an exact top10 when merged with all eligible additions.
Read actual stored live vectors and independently check their normalization
against immutable float16 inputs. This phase is outside served timings.
"""
import hashlib
import json
import math
import os
from pathlib import Path
import statistics

import numpy as np
from measure import CONFIG, WORK, Sources, distribution, limits, matches, open_index, workload, write
from native_truth import Normalizer


def build_and_audit():
    target = CONFIG['initial_plan']['live_insertions']
    base = CONFIG['corpus_count']
    assert target == 65536 and target//256 == 256
    truth,cases = workload()
    validation = list(map(int,np.flatnonzero(truth['splits'] == 'validation')))
    assert len(validation) == len(set(validation)) == 64
    sources = Sources()
    native_normalize = Normalizer()
    try:
        metadata = sources.metadata(0,target)
        distinct = {row['id']:row['where'] for row in cases}
        wanted = sorted(i for i,row in enumerate(metadata) if any(matches(row,where) for where in distinct.values()))
        ids = np.asarray([base+i for i in wanted],dtype=np.uint32)
        eligible = np.asarray([[matches(metadata[i],case['where']) for i in wanted] for case in cases],dtype=bool)
        vectors = np.empty((len(wanted),CONFIG['dim']),dtype=np.float32)
        max_normalization_error = 0.0
        with open_index(prepare_routing=False) as index:
            assert index.count == base+target and not index.deleted_count
            for col,i in enumerate(wanted):
                actual = index.get_vector(base+i)
                source = sources.vectors(i,1)[0].astype(np.float64)
                expected = source/np.linalg.norm(source)
                error = float(np.max(np.abs(actual.astype(np.float64)-expected)))
                assert error < 2e-6
                max_normalization_error = max(max_normalization_error,error)
                vectors[col] = actual
        scores = truth['normalized_queries'].astype(np.float64) @ vectors.astype(np.float64).T
        output = WORK/'live-oracle.npz'
        assert not output.exists()
        with output.open('xb') as stream:
            np.savez(stream,ids=ids,scores=scores,eligible=eligible,allocated_live=np.uint64(target),base_n=np.uint64(base))
            stream.flush();os.fsync(stream.fileno())
        write(WORK/'live-oracle-proof.json',{
            'scope':'all live candidates eligible to at least one frozen predicate, for all 80 queries',
            'ids':len(ids),'allocated_live':target,'base_n':base,
            'source_mapping':f'live_id=base_n+source_id, source_id in [0,{target})',
            'maximum_normalization_error_vs_float64':max_normalization_error,
            'eligibility_per_query':list(map(int,eligible.sum(axis=1))),
            'npz_sha256':hashlib.sha256(output.read_bytes()).hexdigest(),
            'frozen_truth_sha256':hashlib.sha256(Path(CONFIG['truth']).read_bytes()).hexdigest(),
            'exact_window_argument':'No frozen documents changed; all eligible live rows are scored and merged with exact frozen top100 to obtain top10.',
            'memory':limits()})
        ledger = [json.loads(line) for line in (WORK/'ingestion/batches.jsonl').read_text().splitlines()]
        assert len(ledger) == target//256 == 256
        previous_journal,previous_ack = 64,-math.inf
        for i,row in enumerate(ledger):
            assert row['operation'] == 'insert_batch'
            assert row['source_first'] == i*256 and row['count'] == 256
            assert row['ids_first'] == base+i*256 and row['allocated_count'] == base+(i+1)*256
            assert type(row['journal_bytes']) is int and row['journal_bytes'] > previous_journal
            assert math.isfinite(row['ack_ms']) and row['ack_ms'] >= 0
            assert math.isfinite(row['ack_monotonic']) and row['ack_monotonic'] > previous_ack
            previous_journal,previous_ack = row['journal_bytes'],row['ack_monotonic']
        boundaries = {base:64,**{row['allocated_count']:row['journal_bytes'] for row in ledger}}
        assert len(boundaries) == target//256+1 and boundaries[base+target] == previous_journal
        ingestion_report = json.loads((WORK/'ingestion/report.json').read_text())
        producer = ingestion_report['producer_times']
        audited,latencies,concurrent,errors = [],[],[],[]
        distinct_all,distinct_concurrent,snapshot_counts = set(),set(),set()
        previous_count,previous_offset,tail_started = base,64,False
        max_score_error = 0.0
        raw_path = WORK/'ingestion/queries.jsonl'
        output_rows = WORK/'ingestion/audited-queries.jsonl'
        with raw_path.open() as raw, output_rows.open('x') as out:
            for sequence,line in enumerate(raw):
                row = json.loads(line)
                ordinal = row['ordinal']
                assert type(ordinal) is int and ordinal == validation[sequence%64]
                assert type(row['sequence']) is int and row['sequence'] == sequence
                assert row['repeat'] == sequence//64
                assert row['query_id'] == str(truth['query_ids'][ordinal]) == cases[ordinal]['query_id']
                assert row['predicate'] == cases[ordinal]['id']
                assert truth['splits'][ordinal] == 'validation'
                assert type(row['writer_active_at_start']) is bool
                overlaps_actual_write_interval = row['start_monotonic'] < producer['last_ack'] and row['end_monotonic'] > producer['started']
                if row['writer_active_at_start']:
                    assert not tail_started
                else:
                    tail_started = True
                if overlaps_actual_write_interval: distinct_concurrent.add(ordinal)
                distinct_all.add(ordinal)
                assert math.isfinite(row['total_ms']) and row['total_ms'] > 0
                snapshot = row['stats']['snapshot']
                assert type(snapshot['count']) is int
                assert base <= snapshot['count'] <= base+target
                assert (snapshot['count']-base)%256 == 0
                assert snapshot['count'] in boundaries
                assert type(snapshot['journal_bytes']) is int
                assert snapshot['journal_bytes'] == boundaries[snapshot['count']]
                assert snapshot['count'] >= previous_count and snapshot['journal_bytes'] >= previous_offset
                previous_count,previous_offset = snapshot['count'],snapshot['journal_bytes']
                snapshot_counts.add(snapshot['count'])
                assert snapshot['deleted_count'] == 0
                included = eligible[ordinal] & (ids < snapshot['count'])
                expected_cardinality = int(truth['eligible_counts'][0,ordinal])+int(included.sum())
                assert snapshot['filter_cardinality'] == expected_cardinality
                merged = [(float(score),int(doc)) for doc,score in zip(truth['ids'][0,ordinal],truth['scores'][0,ordinal])]
                merged.extend((float(score),int(doc)) for doc,score in zip(ids[included],scores[ordinal,included]))
                merged.sort(key=lambda pair:(-pair[0],pair[1]))
                exact = [doc for score,doc in merged[:10]]
                assert len(exact) == len(set(exact)) == 10
                actual = row['ids']
                assert len(actual) == len(set(actual)) == 10
                assert all(type(doc) is int for doc in actual)
                assert len(row['scores']) == len(actual) == 10
                assert all(math.isfinite(score) for score in row['scores'])
                assert all(a >= b for a,b in zip(row['scores'],row['scores'][1:]))
                for doc,score in zip(actual,row['scores']):
                    assert 0 <= doc < snapshot['count']
                    source_id = doc if doc < base else doc-base
                    meta = sources.metadata(source_id)[0] if doc < base else metadata[source_id]
                    assert matches(meta,cases[ordinal]['where'])
                    if doc < base:
                        vector = native_normalize(sources.vectors(doc,1))[0].astype(np.float64)
                    else:
                        col = int(np.searchsorted(ids,doc))
                        assert col < len(ids) and ids[col] == doc
                        vector = vectors[col].astype(np.float64)
                    expected_score = float(truth['normalized_queries'][ordinal].astype(np.float64) @ vector)
                    error = abs(float(score)-expected_score)
                    assert error < 2e-6
                    max_score_error = max(max_score_error,error)
                recall = len(set(actual)&set(exact))/10
                audited.append(recall);latencies.append(row['total_ms'])
                if overlaps_actual_write_interval: concurrent.append((recall,row['total_ms']))
                out.write(json.dumps({'sequence':row['sequence'],'ordinal':ordinal,'snapshot_count':snapshot['count'],
                    'oracle_ids':exact,'recall10':recall,'filter_cardinality':expected_cardinality,
                    'writer_active_at_start':row['writer_active_at_start'],'overlaps_actual_write_interval':overlaps_actual_write_interval})+'\n')
            out.flush();os.fsync(out.fileno())
        assert len(audited) >= 128 and len(audited)%64 == 0
        assert len(concurrent) >= 1 and distinct_concurrent <= set(validation)
        assert distinct_all == set(validation)
        report = {'status':'pass','phase':'ingestion_snapshot_oracle_audit',
            'queries':len(audited),'queries_overlapping_actual_write_interval':len(concurrent),
            'concurrency_definition':'query_start < last_ACK and query_end > producer_start',
            'distinct_validation_queries':len(distinct_all),
            'distinct_validation_queries_during_ingestion':len(distinct_concurrent),
            'acknowledged_batches':len(ledger),'snapshot_boundaries_available':len(boundaries),
            'distinct_query_snapshots':len(snapshot_counts),
            'query_snapshot_count_min':min(snapshot_counts),'query_snapshot_count_max':max(snapshot_counts),
            'trace_sequences_contiguous_and_panel_order_exact':True,
            'minimum_128_total_queries_verified':True,
            'all_64_distinct_concurrent_queries_covered':distinct_concurrent == set(validation),
            'recall10_all':statistics.mean(audited),'recall10_during_ingestion':statistics.mean(x[0] for x in concurrent),
            'latency_all':distribution(latencies),'latency_during_ingestion':distribution([x[1] for x in concurrent]),
            'maximum_returned_score_error_vs_float64':max_score_error,
            'all_ids_admissible_and_unique':True,'snapshot_cardinalities_exact':True,
            'journal_offsets_match_acknowledged_batches':True,
            'live_candidate_count':len(ids),'raw_sha256':hashlib.sha256(raw_path.read_bytes()).hexdigest(),
            'served_p95_target_met':distribution([x[1] for x in concurrent])['p95_ms'] < 400,
            'dense_recall_target_met':statistics.mean(x[0] for x in concurrent) >= .98,
            'memory':limits()}
        write(WORK/'ingestion/audit.json',report)
        print(json.dumps(report),flush=True)
    finally:
        sources.close()


if __name__ == '__main__':
    build_and_audit()
