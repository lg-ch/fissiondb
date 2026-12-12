"""Concurrent CRUD + acknowledged-tail SIGKILL recovery on the private 113M overlay.

This program is never imported as a benchmark. `worker` writes only to the
configured private overlay and a NEW evidence directory, then publishes ready
and waits for the controller's SIGKILL. `recovery` reopens and audits that state.
It requires completed calibration, ingestion, and the independent live oracle.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import statistics
import threading
import time

import numpy as np

from fissiondb import IdempotencyConflict
from measure import CONFIG, WORK, Sources, call, distribution, limits, memory, open_index, workload, write
from mutation_audit import Change, Ledger, Mutation, Predicate, State, verify_query
from native_truth import Normalizer
from routing import stats as route_stats

OUTPUT = WORK/'mutations'
SCORE_ATOL = 3e-6


def append(stream, value, durable=False):
    stream.write(json.dumps(value, allow_nan=False, sort_keys=True)+'\n')
    stream.flush()
    if durable:
        os.fsync(stream.fileno())


def save_vector(path, vector):
    with path.open('xb') as stream:
        np.save(stream, np.asarray(vector, dtype=np.float32), allow_pickle=False)
        stream.flush()
        os.fsync(stream.fileno())
    return {'file':str(path.relative_to(OUTPUT)), 'sha256':hashlib.sha256(path.read_bytes()).hexdigest()}


def state(metadata, revision):
    return State(metadata.get('bench_group2'), metadata.get('published_at'), revision)


def predicate(case):
    where = case['where']
    return Predicate((where['bench_group2'],), where['published_at']['gte'], where['published_at']['lt'])


def metadata_of(record):
    if record is None:
        return {}
    result = {}
    if record.category is not None:
        result['bench_group2'] = record.category
    if record.date_us is not None:
        result['published_at'] = record.date_us
    return result


def choice():
    chosen = json.loads((WORK/'choice-before-validation.json').read_text())
    return {'nprobe':chosen['chosen_probes'], 'rerank':chosen['rerank'],
            'threads':1, 'memory_bytes':1_000_000_000}


class Audit:
    """Independent state reconstruction; no engine metadata used as the oracle."""
    def __init__(self, initial, sources, truth, cases):
        self.initial, self.sources, self.truth, self.cases = initial, sources, truth, cases
        self.n = CONFIG['corpus_count']
        self.ledger = Ledger(initial['allocated_count'], self.initial_state)
        self.records = []
        self.journal_ends = []
        self.vectors = {}
        self.normalizer = Normalizer()
        with np.load(WORK/'live-oracle.npz', allow_pickle=False) as data:
            self.live = {k:data[k] for k in data.files}
        assert int(self.live['base_n']) == self.n
        assert int(self.live['allocated_live']) == initial['allocated_count']-self.n == CONFIG['initial_plan']['live_insertions']
        assert self.live['scores'].shape == self.live['eligible'].shape == (80, len(self.live['ids']))
        assert len(set(map(int, self.live['ids']))) == len(self.live['ids'])
        assert np.all((self.live['ids'] >= self.n) & (self.live['ids'] < initial['allocated_count']))
        self.initial_metadata = {}

    def initial_state(self, doc_id):
        if doc_id not in self.initial_metadata:
            source_id = doc_id if doc_id < self.n else doc_id-self.n
            self.initial_metadata[doc_id] = self.sources.metadata(source_id)[0]
        return state(self.initial_metadata[doc_id], f'initial:{doc_id}')

    def add(self, row):
        before = self.ledger.at(row['doc_id'], len(self.ledger.events))
        after = None if row['operation'] == 'delete' else state(row['metadata'],
            before.vector_revision if row['operation']=='metadata' else row['vector']['file'])
        self.ledger.append(Mutation(row['sequence'], row['operation'], row['start_ns'], row['ack_ns'],
                                    (Change(row['doc_id'], before, after),)))
        assert row['snapshot']['journal_bytes'] >= (self.journal_ends[-1] if self.journal_ends else self.initial['journal_bytes'])
        self.records.append(row)
        self.journal_ends.append(row['snapshot']['journal_bytes'])

    def vector(self, doc_id, version):
        if version.vector_revision.startswith('initial:'):
            source_id = doc_id if doc_id < self.n else doc_id-self.n
            raw = self.sources.vectors(source_id, 1)
            if doc_id < self.n:
                return self.normalizer(raw)[0]
            value = raw[0].astype(np.float64)
            return (value/np.linalg.norm(value)).astype(np.float32)
        name = version.vector_revision
        if name not in self.vectors:
            path = OUTPUT/name
            row = next(r for r in self.records if r.get('vector', {}).get('file') == name)
            assert hashlib.sha256(path.read_bytes()).hexdigest() == row['vector']['sha256']
            self.vectors[name] = np.load(path, allow_pickle=False)
        return self.vectors[name]

    def epoch(self, raw):
        snapshot = raw['stats']['snapshot']
        possible = []
        for epoch in self.ledger.candidate_epochs(raw['start_ns'],raw['end_ns']):
            expected = self.initial if not epoch else self.records[epoch-1]['snapshot']
            if (snapshot['journal_bytes'] == expected['journal_bytes'] and
                    snapshot['count'] == expected['allocated_count'] and
                    snapshot['deleted_count'] == expected['deleted_count']):
                possible.append(epoch)
        assert possible, 'Unknown or temporally impossible journal snapshot'
        # Repeated deletes retain the same byte boundary and logical state.
        return possible[-1]

    def oracle(self, ordinal, epoch):
        case = self.cases[ordinal]
        changed = [i for i, (seqs, _) in self.ledger.versions.items() if seqs[0] <= epoch]
        changed_array = np.asarray(changed, dtype=np.int64)
        frozen_ids = self.truth['ids'][0, ordinal]
        keep = ~np.isin(frozen_ids, changed_array)
        # A sorted exhaustive top100 still contains the exact unaffected top10
        # when at least ten entries survive. All modified/new vectors are added.
        assert int(keep.sum()) >= 10, 'Need a fresh full oracle: top100 coverage exhausted'
        ids = list(map(int, frozen_ids[keep]))
        scores = list(map(float, self.truth['scores'][0, ordinal][keep]))
        live_keep = self.live['eligible'][ordinal].astype(bool) & ~np.isin(self.live['ids'], changed_array)
        ids.extend(map(int, self.live['ids'][live_keep]))
        scores.extend(map(float, self.live['scores'][ordinal][live_keep]))
        normalized = np.asarray(self.truth['normalized_queries'][ordinal], dtype=np.float64)
        cardinality = int(self.truth['eligible_counts'][0, ordinal]) + int(self.live['eligible'][ordinal].sum())
        for doc_id in changed:
            original = self.ledger.at(doc_id, 0)
            current = self.ledger.at(doc_id, epoch)
            cardinality += int(predicate(case).matches(current)) - int(predicate(case).matches(original))
            if predicate(case).matches(current):
                ids.append(doc_id)
                scores.append(float(np.dot(normalized, self.vector(doc_id, current).astype(np.float64))))
        assert len(ids) == len(set(ids)) and len(ids) >= 10
        ranked = sorted(zip(scores, ids), key=lambda value:(-value[0],value[1]))
        return {'ids':[i for _,i in ranked[:10]], 'scores':[s for s,_ in ranked[:10]],
                'eligible_count':cardinality, 'unmodified_base_top100_survivors':int(keep.sum()),
                'boundary_gap':ranked[9][0]-ranked[10][0] if len(ranked)>10 else None,
                'candidate_coverage':'exact base top100 surviving prefix + all eligible live + current overrides'}

    def check(self, raw):
        ordinal = raw['ordinal']
        epoch = self.epoch(raw)
        condition = predicate(self.cases[ordinal])
        q = np.asarray(self.truth['normalized_queries'][ordinal], dtype=np.float64)
        expected_score = lambda doc, version:float(np.dot(q, self.vector(doc, version).astype(np.float64)))
        timing = verify_query(self.ledger, start_ns=raw['start_ns'], end_ns=raw['end_ns'],
            ids=raw['ids'], scores=raw['scores'], predicate=condition,
            expected_score=expected_score, score_atol=SCORE_ATOL)
        assert epoch in timing['admissible_epochs']
        for doc_id, score in zip(raw['ids'],raw['scores']):
            version = self.ledger.at(doc_id,epoch)
            assert condition.matches(version), 'Stale/deleted/wrong-filter hit'
            assert abs(score-expected_score(doc_id,version)) <= SCORE_ATOL, 'Stale vector score'
        oracle = self.oracle(ordinal,epoch)
        assert raw['stats']['snapshot']['filter_cardinality'] == oracle['eligible_count']
        return {'ordinal':ordinal,'query_id':raw['query_id'],'epoch':epoch,
            'journal_end':raw['stats']['snapshot']['journal_bytes'], 'oracle':oracle,
            'recall10':len(set(raw['ids']) & set(oracle['ids']))/10,
            'numeric_boundary_ambiguous':oracle['boundary_gap'] is not None and oracle['boundary_gap'] <= 2*SCORE_ATOL,
            'membership_scores_and_snapshot_verified':True}


def verify_browse(index, doc_id, current):
    page = index.documents(start_id=doc_id,limit=1)['rows']
    if current is None:
        assert not page or page[0]['id'] != doc_id
    else:
        assert page and page[0]['id'] == doc_id
        assert page[0]['metadata'] == metadata_of(current)


def sentinel(index, query, sources, doc_id, current, previous, cases):
    version = current if current is not None else previous
    if version is not None and not version.vector_revision.startswith('initial:'):
        vector = np.load(OUTPUT/version.vector_revision, allow_pickle=False)
    else:
        source_id = doc_id if doc_id < CONFIG['corpus_count'] else (doc_id-CONFIG['corpus_count'])%CONFIG['initial_plan']['live_insertions']
        vector = sources.vectors(source_id,1)[0]
    ids, scores, _ = query.search(vector, allowed_ids=[doc_id])
    assert list(map(int,ids)) == ([] if current is None else [doc_id])
    if current is not None:
        assert abs(float(scores[0])-1) <= SCORE_ATOL
        np.testing.assert_allclose(index.get_vector(doc_id), vector/np.linalg.norm(vector), atol=SCORE_ATOL, rtol=0)
    else:
        try:
            index.get_vector(doc_id)
        except ValueError:
            pass
        else:
            raise AssertionError('Deleted vector is still readable')
    for case in cases:
        ids, _, _ = query.search(vector, allowed_ids=[doc_id], where=case['where'])
        assert list(map(int,ids)) == ([doc_id] if predicate(case).matches(current) else [])


def summary(rows):
    assert rows
    return {'queries':len(rows),'recall10':statistics.mean(r['recall10'] for r in rows),
            'ambiguous_numeric_boundaries':sum(r['numeric_boundary_ambiguous'] for r in rows)}


def worker():
    OUTPUT.mkdir(exist_ok=False)
    (OUTPUT/'vectors').mkdir()
    limits()
    truth,cases = workload()
    validation = list(map(int,np.flatnonzero(truth['splits'] == 'validation')))
    unique_cases = list({json.dumps(c['where'],sort_keys=True):c for c in cases}.values())
    sources = Sources()
    started = time.monotonic_ns()
    index = open_index()  # Deliberately never closed on success: controller kills this process.
    opening_seconds = (time.monotonic_ns()-started)/1e9
    initial = index.stats()
    assert initial['allocated_count'] == CONFIG['corpus_count']+CONFIG['initial_plan']['live_insertions'] and initial['deleted_count'] == 0
    write(OUTPUT/'initial.json',initial)
    audit = Audit(initial,sources,truth,cases)
    base_targets = list(dict.fromkeys(int(truth['ids'][0,i,0]) for i in validation))[:8]
    live_targets = list(map(int,audit.live['ids'][:8]))
    assert len(base_targets) == len(live_targets) == 8
    write(OUTPUT/'plan.json',{'base_targets':base_targets,'live_targets':live_targets,
        'new_insertions':8,'queries':validation,'choice':choice(),'score_tolerance':SCORE_ATOL,
        'initial_count':initial['allocated_count'],'oracle_sha256':hashlib.sha256((WORK/'live-oracle.npz').read_bytes()).hexdigest()})
    stop, reader_started, writer_active = threading.Event(),threading.Event(),threading.Event()
    writer_active.set()
    errors, latency = [],[]
    def reader(path, minimum=64):
        try:
            with index.context(**choice()) as query, path.open('x') as raw:
                query.residual_io(direct=True)
                counter = 0
                while not stop.is_set() or counter < minimum:
                    ordinal = validation[counter%len(validation)]
                    before = time.monotonic_ns()
                    active_at_start = writer_active.is_set()
                    reader_started.set()
                    row = call(query,truth['queries'][ordinal],cases[ordinal],ordinal)
                    row.update(start_ns=before,end_ns=time.monotonic_ns(),writer_active_at_start=active_at_start)
                    append(raw,row)
                    latency.append(row['total_ms'])
                    counter += 1
                raw.flush();os.fsync(raw.fileno())
        except BaseException as exc:
            errors.append(repr(exc));stop.set()
    thread = threading.Thread(target=reader,args=(OUTPUT/'queries.jsonl',),daemon=True)
    thread.start()
    assert reader_started.wait(60)
    receipts, sentinel_rows = [],[]
    with (OUTPUT/'ledger.jsonl').open('x') as ledger, (OUTPUT/'intents.jsonl').open('x') as intents, \
            (OUTPUT/'sentinels.jsonl').open('x') as sentinel_log, index.context(**choice()) as exact:
        exact.residual_io(direct=True)
        def mutate(operation, doc_id=None, metadata=None, source_id=None, token=None):
            assert not errors,errors
            sequence = len(audit.records)+1
            vector = sources.vectors(source_id,1)[0] if source_id is not None else None
            intent = {'sequence':sequence,'operation':operation,'doc_id':doc_id,
                'metadata':metadata,'source_id':source_id,'idempotency_key':token,
                'input_vector_sha256':hashlib.sha256(vector.tobytes()).hexdigest() if vector is not None else None}
            append(intents,intent,True)
            before_ns = time.monotonic_ns()
            if operation == 'insert':
                doc_id = index.insert(vector,metadata,idempotency_key=token)
            elif operation == 'update':
                index.update(doc_id,vector,metadata)
            elif operation == 'metadata':
                index.set_metadata(doc_id,metadata)
            elif operation == 'delete':
                index.delete(doc_id)
            else:
                raise ValueError(operation)
            ack_ns = time.monotonic_ns()
            row = {**intent,'doc_id':int(doc_id),'start_ns':before_ns,'ack_ns':ack_ns,
                   'ack_ms':(ack_ns-before_ns)/1e6,'snapshot':index.stats()}
            if operation != 'delete':
                current_vector = index.get_vector(doc_id)
                if vector is not None:
                    unit = vector.astype(np.float64);unit /= np.linalg.norm(unit)
                    np.testing.assert_allclose(current_vector,unit,atol=SCORE_ATOL,rtol=0)
                row['vector'] = save_vector(OUTPUT/'vectors'/f'{sequence:04d}-{doc_id}.npy',current_vector)
            previous = audit.ledger.at(doc_id,len(audit.records))
            append(ledger,row,True)
            audit.add(row)
            current = audit.ledger.at(doc_id,len(audit.records))
            sentinel(index,exact,sources,doc_id,current,previous,unique_cases)
            result = {'sequence':sequence,'doc_id':doc_id,'operation':operation,
                      'checked':'exact allowed-ID + both category/date predicates + current vector; browse deferred until timed reader stops'}
            append(sentinel_log,result,True);sentinel_rows.append(result)
            return doc_id

        for offset, doc_id in enumerate(base_targets+live_targets):
            case = unique_cases[offset%len(unique_cases)]
            where = case['where']
            inside = {'bench_group2':where['bench_group2'],'published_at':where['published_at']['gte']+offset}
            outside = {'bench_group2':'g1' if inside['bench_group2']=='g0' else 'g0',
                       'published_at':where['published_at']['lt']}
            mutate('metadata',doc_id,{})
            mutate('metadata',doc_id,inside)
            mutate('update',doc_id,outside,source_id=(2_000_000+offset*7919)%CONFIG['corpus_count'])
            mutate('update',doc_id,inside,source_id=(3_000_000+offset*7907)%CONFIG['corpus_count'])
            if offset%4 == 0:
                mutate('delete',doc_id)
                mutate('delete',doc_id)
                before = index.stats()
                try:
                    index.update(doc_id,sources.vectors(10,1)[0],inside)
                except OSError:
                    pass
                else:
                    raise AssertionError('Update resurrected a deleted ID')
                assert index.stats()['journal_bytes'] == before['journal_bytes']
            if doc_id >= CONFIG['corpus_count']:
                source_id = doc_id-CONFIG['corpus_count']
                before = index.stats()
                assert index.insert(sources.vectors(source_id,1)[0],sources.metadata(source_id)[0],
                                    idempotency_key=f'113m-live-{source_id}') == doc_id
                assert index.stats()['journal_bytes'] == before['journal_bytes']
                try:
                    index.insert(sources.vectors(source_id,1)[0],{},idempotency_key=f'113m-live-{source_id}')
                except IdempotencyConflict:
                    pass
                else:
                    raise AssertionError('Conflicting receipt payload was accepted')
                assert index.stats()['journal_bytes'] == before['journal_bytes']
                current = audit.ledger.at(doc_id,len(audit.records))
                sentinel(index,exact,sources,doc_id,current,current,unique_cases)
                receipts.append({'doc_id':doc_id,'receipt_survives_update_or_delete':True,
                                 'conflicting_payload_rejected':True})
        new_ids = []
        for offset in range(8):
            where = unique_cases[offset%len(unique_cases)]['where']
            metadata = {'bench_group2':where['bench_group2'],'published_at':where['published_at']['gte']+1}
            doc_id = mutate('insert',metadata=metadata,source_id=4_000_000+offset,
                            token=f'113m-mutation-new-{offset}')
            assert doc_id == initial['allocated_count']+offset
            new_ids.append(doc_id)
            mutate('update',doc_id,metadata,source_id=5_000_000+offset)
            if offset%2 == 0:
                mutate('delete',doc_id)
        checkpoint_started = time.monotonic_ns()
        index.pack_live()
        checkpoint_ms = (time.monotonic_ns()-checkpoint_started)/1e6
        # Explicit acknowledged tail after checkpoint; retained for SIGKILL.
        tail_id = new_ids[-1]
        tail_metadata = {'bench_group2':unique_cases[0]['where']['bench_group2'],
                         'published_at':unique_cases[0]['where']['published_at']['gte']+1}
        mutate('update',tail_id,tail_metadata,source_id=6_000_001)
        mutate('delete',new_ids[-2])  # Repeated tombstone remains idempotent.
    writer_active.clear()
    stop.set();thread.join(timeout=600)
    assert not thread.is_alive() and not errors,errors
    browse_started = time.monotonic_ns()
    for doc_id in audit.ledger.versions:
        verify_browse(index,doc_id,audit.ledger.at(doc_id,len(audit.records)))
    browse_ms = (time.monotonic_ns()-browse_started)/1e6
    checked = []
    with (OUTPUT/'query-audit.jsonl').open('x') as evidence:
        for line in (OUTPUT/'queries.jsonl').open():
            row = audit.check(json.loads(line));append(evidence,row);checked.append(row)
        evidence.flush();os.fsync(evidence.fileno())
    assert any(r['epoch']>0 for r in checked)
    overlapping, while_active = [],[]
    for raw in map(json.loads,(OUTPUT/'queries.jsonl').read_text().splitlines()):
        if raw['writer_active_at_start']:
            while_active.append(raw['total_ms'])
        if any(event.start_ns <= raw['end_ns'] and event.ack_ns >= raw['start_ns']
               for event in audit.ledger.events):
            overlapping.append(raw['total_ms'])
    assert overlapping,'No measured query overlapped a mutation call'
    expected = {str(doc):{'state':None if audit.ledger.at(doc,len(audit.records)) is None else
        metadata_of(audit.ledger.at(doc,len(audit.records))),
        'revision':None if audit.ledger.at(doc,len(audit.records)) is None else audit.ledger.at(doc,len(audit.records)).vector_revision}
        for doc in audit.ledger.versions}
    write(OUTPUT/'expected-final.json',{'documents':expected,'index':index.stats()})
    write(OUTPUT/'receipts.json',receipts)
    ready = {'status':'ready_for_controller_sigkill','pid':os.getpid(),
        'scope':'real 113M private overlay; concurrent insert/update/delete/metadata + exact snapshot audit',
        'opening_seconds':opening_seconds,'phase_seconds':(time.monotonic_ns()-started)/1e9,
        'mutations':len(audit.records),'sentinels':len(sentinel_rows),'overlap_queries':len(overlapping),
        'served_latency':distribution(latency),'snapshot_audit':summary(checked),
        'latency_during_mutation_phase':distribution(while_active),
        'latency_overlapping_write_call':distribution(overlapping),
        'write_ack':distribution([r['ack_ms'] for r in audit.records]),
        'checkpoint_ms':checkpoint_ms,'browse_after_timed_reader_ms':browse_ms,
        'index':index.stats(),'routing_preparation':index._experiment_routing_prepare,'routing_stats':route_stats(index),'memory':limits(),
        'ledger_sha256':hashlib.sha256((OUTPUT/'ledger.jsonl').read_bytes()).hexdigest(),
        'raw_queries_sha256':hashlib.sha256((OUTPUT/'queries.jsonl').read_bytes()).hexdigest(),
        'oracle_boundary_tolerance':SCORE_ATOL,'no_graceful_close':True}
    # Keep read traffic active while the controller kills the process. This
    # additional unfinished file is not included in the audited durable pass.
    stop.clear()
    reader_started.clear()
    thread = threading.Thread(target=reader,args=(OUTPUT/'crash-wait-queries.jsonl',0),daemon=True)
    thread.start()
    assert reader_started.wait(60)
    write(OUTPUT/'ready.json',ready)
    while True:
        if errors:
            raise RuntimeError(errors)
        time.sleep(1)


def recovery():
    ready = json.loads((OUTPUT/'ready.json').read_text())
    initial = json.loads((OUTPUT/'initial.json').read_text())
    expected = json.loads((OUTPUT/'expected-final.json').read_text())
    assert hashlib.sha256((OUTPUT/'ledger.jsonl').read_bytes()).hexdigest() == ready['ledger_sha256']
    destination = OUTPUT/'recovery'
    destination.mkdir(exist_ok=False)
    limits()
    truth,cases = workload()
    sources = Sources()
    audit = Audit(initial,sources,truth,cases)
    for line in (OUTPUT/'ledger.jsonl').open():
        audit.add(json.loads(line))
    unique_cases = list({json.dumps(c['where'],sort_keys=True):c for c in cases}.values())
    before_open = time.perf_counter()
    try:
        with open_index() as index, index.context(**choice()) as query:
            query.residual_io(direct=True)
            opening_seconds = time.perf_counter()-before_open
            current = index.stats()
            for name in ('allocated_count','deleted_count','journal_bytes','idempotency_records'):
                assert current[name] == expected['index'][name],f'Lost acknowledged state: {name}'
            for doc_id in audit.ledger.versions:
                latest = audit.ledger.at(doc_id,len(audit.records))
                previous = next((audit.ledger.at(doc_id,e) for e in range(len(audit.records)-1,-1,-1)
                                 if audit.ledger.at(doc_id,e) is not None),None)
                sentinel(index,query,sources,doc_id,latest,previous,unique_cases)
                verify_browse(index,doc_id,latest)
            validation = list(map(int,np.flatnonzero(truth['splits']=='validation')))
            rows, latency = [],[]
            with (destination/'queries.jsonl').open('x') as raw, (destination/'audit.jsonl').open('x') as checked:
                for ordinal in validation:
                    start_ns = time.monotonic_ns()
                    row = call(query,truth['queries'][ordinal],cases[ordinal],ordinal)
                    row.update(start_ns=start_ns,end_ns=time.monotonic_ns())
                    append(raw,row);latency.append(row['total_ms'])
                    proof = audit.check(row);append(checked,proof);rows.append(proof)
                raw.flush();os.fsync(raw.fileno());checked.flush();os.fsync(checked.fileno())
            # Retry acknowledged original insertion requests after crash. Each
            # must return its original ID, including updated and deleted IDs.
            for doc_id in json.loads((OUTPUT/'plan.json').read_text())['live_targets']:
                source_id = doc_id-CONFIG['corpus_count']
                before = index.stats()['journal_bytes']
                assert index.insert(sources.vectors(source_id,1)[0],sources.metadata(source_id)[0],
                                    idempotency_key=f'113m-live-{source_id}') == doc_id
                assert index.stats()['journal_bytes'] == before
            for row in audit.records:
                if row['operation']=='insert':
                    before = index.stats()['journal_bytes']
                    assert index.insert(sources.vectors(row['source_id'],1)[0],row['metadata'],
                                        idempotency_key=row['idempotency_key']) == row['doc_id']
                    assert index.stats()['journal_bytes'] == before
            for doc_id in audit.ledger.versions:
                latest = audit.ledger.at(doc_id,len(audit.records))
                sentinel(index,query,sources,doc_id,latest,latest,unique_cases)
            final_stats = index.stats()
            final_route_stats = route_stats(index)
            routing_preparation = index._experiment_routing_prepare
        report = {'status':'complete','phase':'post_sigkill_recovery','opening_seconds':opening_seconds,
            'validation_queries':len(rows),'crud_targets':len(audit.ledger.versions),
            'served_latency':distribution(latency),'snapshot_audit':summary(rows),
            'acknowledged_state_preserved':True,'idempotency_receipts_preserved':True,
            'index':final_stats,'routing_preparation':routing_preparation,'routing_stats':final_route_stats,'memory':limits(),'worker_ready_sha256':hashlib.sha256((OUTPUT/'ready.json').read_bytes()).hexdigest()}
        write(destination/'report.json',report)
        print(json.dumps(report),flush=True)
    finally:
        sources.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode',choices=('worker','recovery'))
    args = parser.parse_args()
    try:
        worker() if args.mode=='worker' else recovery()
    except BaseException as exc:
        if OUTPUT.exists():
            write(OUTPUT/f'{args.mode}-failure.json',{'error':repr(exc),'memory':memory()})
        raise
