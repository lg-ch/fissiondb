"""Post-recovery ANN self-retrieval/deletion check over broad 113M filters.

No CRUD or explicit pack operation. Normal live open/close may rebuild or
checkpoint derived files; the authoritative journal and logical counters must
remain unchanged. This is separate from the 64-query panel and its 400 ms goal.
Run only after recovery, in a fresh 4 GB cgroup, through the campaign controller.
"""
import hashlib
import json
import math
from pathlib import Path
import time

import numpy as np

from measure import CONFIG, WORK, Sources, distribution, limits, memory, open_index, workload, write
from mask import stats as mask_stats
from mutations import Audit, SCORE_ATOL, append, choice, metadata_of, predicate

OUTPUT = WORK/'ann-crud'
TOP_K = 100
FROZEN_PROBES = 12288
FROZEN_RERANK = 400
LOGICAL_COUNTERS = ('allocated_count','deleted_count','journal_bytes','idempotency_records')


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        while chunk := stream.read(1024*1024):
            digest.update(chunk)
    return digest.hexdigest()


def classify_live_target(target, ids, scores, self_score, *, top_k=TOP_K, tolerance=SCORE_ATOL):
    """Observed self-retrieval; numerical ties never become an inferred hit."""
    if len(ids)!=len(scores) or not all(math.isfinite(score) for score in scores):
        return {'outcome':'self_score_mismatch','found':target in ids,'rank':None,
                'limitation':'Invalid score array cannot establish self-retrieval.'}
    if target in ids:
        position = ids.index(target)
        if abs(scores[position]-self_score) > tolerance or abs(scores[position]-1) > tolerance:
            return {'outcome':'self_score_mismatch','found':True,'rank':position+1}
        return {'outcome':'found','found':True,'rank':position+1}
    if len(ids) == top_k and scores[-1] >= self_score-2*tolerance:
        return {'outcome':'inconclusive_ties','found':False,'rank':None,
                'limitation':'The full returned window is at least the self score within numerical tolerance; '
                             'more than 100 tied or nearly tied IDs may exclude this target. No exhaustive tie count was run.'}
    return {'outcome':'missing_target','found':False,'rank':None,
            'limitation':'The eligible target was not retrieved in the requested ANN window. '
                         'This records a self-retrieval miss, not an exhaustive rank claim.'}


def last_live_version(audit, doc_id, epoch):
    current = audit.ledger.at(doc_id,epoch)
    if current is not None:
        return current
    for candidate in range(epoch-1,-1,-1):
        previous = audit.ledger.at(doc_id,candidate)
        if previous is not None:
            return previous
    raise AssertionError(f'No pre-deletion vector/metadata version for {doc_id}')


def logical_counters(stats):
    return {name:stats[name] for name in LOGICAL_COUNTERS}


def audit_returned_hits(audit, epoch, case, normalized_query, raw, expected, expected_cardinality):
    """Check every returned ID against independent final metadata/vector state."""
    errors = []
    ids, scores = raw['ids'],raw['scores']
    snapshot = raw['stats'].get('snapshot',{})
    if (snapshot.get('count') != expected['allocated_count'] or
            snapshot.get('journal_bytes') != expected['journal_bytes'] or
            snapshot.get('deleted_count') != expected['deleted_count']):
        errors.append('snapshot_does_not_match_final_recovered_state')
    cardinality = snapshot.get('filter_cardinality')
    if not isinstance(cardinality,int) or cardinality <= 4096:
        errors.append('filter_cardinality_does_not_prove_broad_ann_route')
    if cardinality != expected_cardinality:
        errors.append('filter_cardinality_differs_from_independent_final_state')
    if len(ids) != len(scores) or len(ids) > TOP_K or len(ids) != len(set(ids)):
        errors.append('invalid_result_lengths_or_duplicate_ids')
    if not all(math.isfinite(score) for score in scores):
        errors.append('nonfinite_scores')
    if any(scores[i] < scores[i+1]-SCORE_ATOL for i in range(len(scores)-1)):
        errors.append('scores_not_descending')
    maximum_error = 0.0
    for doc_id,score in zip(ids,scores):
        version = audit.ledger.at(doc_id,epoch)
        if not predicate(case).matches(version):
            errors.append(f'inadmissible_or_deleted_id:{doc_id}')
            continue
        expected_score = float(np.dot(normalized_query.astype(np.float64),
                                      audit.vector(doc_id,version).astype(np.float64)))
        error = abs(score-expected_score)
        maximum_error = max(maximum_error,error)
        if not math.isfinite(error) or error > SCORE_ATOL:
            errors.append(f'stale_or_incorrect_score:{doc_id}')
    return {'errors':errors,'maximum_returned_score_error':maximum_error,
            'returned_ids_checked':len(ids),'filter_cardinality':cardinality,
            'expected_filter_cardinality':expected_cardinality}


def group_for(doc_id, base_count, initial_count):
    return 'base' if doc_id < base_count else 'ingested_live' if doc_id < initial_count else 'mutation_insert'


def run():
    OUTPUT.mkdir(exist_ok=False)
    limits()
    mutation_dir = WORK/'mutations'
    recovered = json.loads((mutation_dir/'recovery/report.json').read_text())
    assert recovered['status'] == 'complete' and recovered['validation_queries'] == 64
    assert recovered['acknowledged_state_preserved'] and recovered['idempotency_receipts_preserved']
    ready = json.loads((mutation_dir/'ready.json').read_text())
    assert sha256(mutation_dir/'ledger.jsonl') == ready['ledger_sha256']
    initial = json.loads((mutation_dir/'initial.json').read_text())
    expected = json.loads((mutation_dir/'expected-final.json').read_text())['index']
    plan = json.loads((mutation_dir/'plan.json').read_text())
    assert logical_counters(recovered['index']) == logical_counters(expected)
    parameters = choice()
    assert parameters['nprobe'] == FROZEN_PROBES and parameters['rerank'] == FROZEN_RERANK
    assert TOP_K <= parameters['rerank']
    truth,cases = workload()
    sources = Sources()
    try:
        audit = Audit(initial,sources,truth,cases)
        with (mutation_dir/'ledger.jsonl').open() as stream:
            for line in stream:
                audit.add(json.loads(line))
        epoch = len(audit.records)
        new_ids = [r['doc_id'] for r in audit.records if r['operation']=='insert']
        targets = plan['base_targets']+plan['live_targets']+new_ids
        assert len(targets) == len(set(targets)) == 24 and set(targets) == set(audit.ledger.versions)
        groups = [group_for(doc,CONFIG['corpus_count'],initial['allocated_count']) for doc in targets]
        assert all(groups.count(group)==8 for group in ('base','ingested_live','mutation_insert'))
        # Predicates and cardinalities remain the certified broad workload.
        unique = {}
        for ordinal,case in enumerate(cases):
            unique.setdefault(json.dumps(case['where'],sort_keys=True),(ordinal,case))
        assert len(unique)==2
        cardinalities = {key:audit.oracle(ordinal,epoch)['eligible_count']
                         for key,(ordinal,_) in unique.items()}
        assert all(value>4096 for value in cardinalities.values())
        journal = Path(CONFIG['live'])/'live.log'
        hash_started = time.perf_counter()
        journal_before = sha256(journal)
        hash_before_seconds = time.perf_counter()-hash_started
        opening = time.perf_counter()
        results,latencies = [],[]
        with open_index(prepare_routing=False) as index, index.context(**parameters) as query, \
                (OUTPUT/'queries.jsonl').open('x') as raw, (OUTPUT/'audit.jsonl').open('x') as checked:
            query.residual_io(direct=True)
            opening_seconds = time.perf_counter()-opening
            before = index.stats()
            assert logical_counters(before) == logical_counters(expected)
            for doc_id in targets:
                current = audit.ledger.at(doc_id,epoch)
                previous = last_live_version(audit,doc_id,epoch)
                represented = current if current is not None else previous
                eligible_cases = [(key,ordinal,case) for key,(ordinal,case) in unique.items()
                                  if predicate(case).matches(represented)]
                assert len(eligible_cases)==1, 'Target has no unique certified broad filter'
                key,ordinal,case = eligible_cases[0]
                expected_vector = audit.vector(doc_id,represented)
                access_error = None
                if current is not None:
                    vector = index.get_vector(doc_id)
                    assert np.array_equal(vector,expected_vector), 'Current target vector differs from captured final version'
                else:
                    vector = expected_vector
                    try:
                        index.get_vector(doc_id)
                    except ValueError:
                        pass
                    else:
                        access_error = 'deleted_target_vector_remains_readable'
                normalized_query = audit.normalizer(vector[None,:],query=True)[0]
                self_score = float(np.dot(normalized_query.astype(np.float64),expected_vector.astype(np.float64)))
                assert abs(self_score-1)<=SCORE_ATOL, 'Invalid self-query normalization'
                started_ns = time.monotonic_ns()
                # Deliberately no allowed_ids, diagnostic_ids or other ID hint.
                ids,scores,stats = query.search(vector,top_k=TOP_K,where=case['where'])
                ended_ns = time.monotonic_ns()
                row = {'frozen_filter_mask_stats':mask_stats(query,CONFIG['exact_filter_mask']),'target_id':doc_id,'group':group_for(doc_id,CONFIG['corpus_count'],initial['allocated_count']),
                    'purpose':'current_vector_self_retrieval' if current is not None else 'deleted_previous_vector',
                    'predicate_ordinal':ordinal,'predicate':case['id'],'where':case['where'],
                    'represented_metadata':metadata_of(represented),'vector_revision':represented.vector_revision,
                    'query_vector_sha256':hashlib.sha256(vector.tobytes()).hexdigest(),
                    'top_k':TOP_K,'nprobe':parameters['nprobe'],'rerank':parameters['rerank'],
                    'allowed_ids_used':False,'diagnostic_ids_used':False,'self_score':self_score,
                    'ids':list(map(int,ids)),'scores':list(map(float,scores)),'stats':stats,
                    'start_ns':started_ns,'end_ns':ended_ns,'total_ms':(ended_ns-started_ns)/1e6}
                append(raw,row,True)
                proof = audit_returned_hits(audit,epoch,case,normalized_query,row,expected,cardinalities[key])
                if access_error:
                    proof['errors'].append(access_error)
                if current is not None:
                    target = classify_live_target(doc_id,row['ids'],row['scores'],self_score)
                else:
                    target = {'outcome':'deleted_absent' if doc_id not in row['ids'] and access_error is None else 'deleted_visible',
                              'found':doc_id in row['ids'],'rank':None,'get_vector_refused':access_error is None}
                result = {'target_id':doc_id,'group':row['group'],'purpose':row['purpose'],
                          'target':target,'audit':proof,'total_ms':row['total_ms']}
                append(checked,result,True);results.append(result);latencies.append(row['total_ms'])
            after = index.stats()
            assert logical_counters(after)==logical_counters(before), 'Logical state changed during read checks'
        hash_started = time.perf_counter()
        journal_after = sha256(journal)
        hash_after_seconds = time.perf_counter()-hash_started
        assert journal_before==journal_after, 'Authoritative journal changed during open/read/close'
        live = [r for r in results if r['purpose']=='current_vector_self_retrieval']
        deleted = [r for r in results if r['purpose']=='deleted_previous_vector']
        counts = {name:sum(r['target']['outcome']==name for r in results) for name in
                  ('found','missing_target','inconclusive_ties','self_score_mismatch','deleted_absent','deleted_visible')}
        integrity_failures = [r['target_id'] for r in results if r['audit']['errors']]
        status = ('fail' if integrity_failures or counts['missing_target'] or counts['self_score_mismatch'] or counts['deleted_visible']
                  else 'inconclusive' if counts['inconclusive_ties'] else 'pass')
        report = {'status':status,'phase':'post_recovery_broad_filter_ann_crud','completed_targets':len(results),
            'scope':'Self-retrieval at100 and deletion visibility on 24 mutated targets; separate from panel recall and the 400ms target.',
            'base_corpus_count':CONFIG['corpus_count'],'frozen_choice':parameters,'top_k':TOP_K,
            'live_targets':len(live),'deleted_targets':len(deleted),'outcomes':counts,
            'self_retrieval_at100_observed':counts['found']/len(live) if live else None,
            'missing_target_ids':[r['target_id'] for r in results if r['target']['outcome']=='missing_target'],
            'tie_ambiguous_target_ids':[r['target_id'] for r in results if r['target']['outcome']=='inconclusive_ties'],
            'integrity_failure_target_ids':integrity_failures,'latency_separate_diagnostic':distribution(latencies),
            'all_snapshots_broad_ann':all(isinstance(r['audit']['filter_cardinality'],int) and
                                        r['audit']['filter_cardinality']>4096 for r in results),
            'all_returned_ids_and_scores_verified':not integrity_failures,
            'maximum_returned_score_error':max(r['audit']['maximum_returned_score_error'] for r in results),
            'opening_seconds':opening_seconds,'journal_hash_before_seconds':hash_before_seconds,
            'journal_hash_after_seconds':hash_after_seconds,'journal_sha256':journal_after,
            'logical_counters_unchanged':logical_counters(after),'journal_unchanged':True,
            'explicit_mutations_or_pack':False,'derived_open_close_maintenance_possible':True,
            'primary_panel_recall_measured':False,'primary_400ms_goal_evaluated':False,
            'score_tolerance':SCORE_ATOL,'tie_tolerance':2*SCORE_ATOL,'memory':limits(),
            'ledger_sha256':sha256(mutation_dir/'ledger.jsonl'),
            'recovery_report_sha256':sha256(mutation_dir/'recovery/report.json'),
            'raw_queries_sha256':sha256(OUTPUT/'queries.jsonl'),'audit_sha256':sha256(OUTPUT/'audit.jsonl')}
        write(OUTPUT/'report.json',report)
        print(json.dumps(report),flush=True)
        return report
    finally:
        sources.close()


if __name__ == '__main__':
    try:
        report = run()
    except Exception as exc:
        if OUTPUT.exists():
            write(OUTPUT/'failure.json',{'error':repr(exc),'memory':memory()})
        raise
    if report['status']!='pass':
        raise SystemExit(2)
