import argparse
from collections import Counter
import datetime
import hashlib
import json
from pathlib import Path
import sqlite3

import numpy as np


def read(path):
    return json.loads(Path(path).read_text())


def rows(path):
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line]


def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda: f.read(1024*1024), b''):
            h.update(block)
    return h.hexdigest()


def rrf(a, b, k=60, top=10):
    score = {}
    for branch in (a, b):
        for rank, doc in enumerate(dict.fromkeys(branch), 1):
            score[doc] = score.get(doc, 0.) + 1/(k+rank)
    ids = sorted(score, key=lambda doc: (-score[doc], doc))[:top]
    return ids, [score[doc] for doc in ids]


def flat(obj, prefix=''):
    for key, value in obj.items():
        if isinstance(value, dict):
            yield from flat(value, prefix+key+'.')
        else:
            yield prefix+key, value


def matches(where, meta):
    for field, condition in where.items():
        if field not in meta:
            return False
        value = meta[field]
        if not isinstance(condition, dict):
            if isinstance(condition, (list, tuple)):
                if value not in condition:
                    return False
            elif value != condition:
                return False
            continue
        for op, bound in condition.items():
            if op == 'eq': ok = value == bound
            elif op == 'in': ok = value in bound
            elif op == 'gt': ok = value > bound
            elif op == 'gte': ok = value >= bound
            elif op == 'lt': ok = value < bound
            elif op == 'lte': ok = value <= bound
            else: raise AssertionError(('unsupported predicate', op))
            if not ok:
                return False
    return True


def audit(runtime, output, unaligned_oracle, interrupted=False):
    progress = read(runtime/'progress.json')
    assert progress['state'] == 'complete_verified' or (interrupted and progress['state'] == 'failed'), progress
    plan = read(runtime/'plan.json')
    prep = read(Path(plan['study'])/'report.json')
    old, new = (rows(runtime/('baseline-'+name+'.jsonl')) for name in ('old','candidate'))
    assert len(old) == len(new) > 0
    baseline_fields = ('case','query_id','ids','scores','lexical_ids','lexical_scores','dense_ids','dense_scores')
    allocation_differences = []
    for i, (a, b) in enumerate(zip(old, new)):
        for key in baseline_fields:
            assert a[key] == b[key], ('baseline', i, key)
        aa, bb = dict(flat(a['stats'])), dict(flat(b['stats']))
        assert set(aa) == set(bb)
        for key, value in aa.items():
            if key.endswith(('_ms','_ns','_us')):
                continue
            if key in ('vector.owned_bytes','vector.metadata.scratch_bytes'):
                if value != bb[key]:
                    allocation_differences.append(dict(row=i, key=key, delta=bb[key]-value))
                continue
            assert value == bb[key], ('baseline counter', i, key, value, bb[key])
    static = {(r['case'],r['query_id']):r for r in new}
    empty = rows(runtime/'empty-overlay.jsonl')
    for row in empty:
        prior = static[row['case'],row['query_id']]
        for key in ('ids','scores'):
            assert row[key] == prior[key], ('empty overlay', key)
        for key in ('lexical_ids','lexical_scores','dense_ids','dense_scores'):
            assert row['stats'][key] == prior[key], ('empty overlay branch', key)
        aa,bb=dict(flat(row['stats']['vector'])),dict(flat(prior['stats']['vector']))
        for key,value in aa.items():
            if not key.endswith(('_ms','_ns','_us')):
                assert value == bb[key], ('empty vector counter',key)

    operations = rows(runtime/'operations.jsonl')
    assert [o['receipt']['sequence'] for o in operations] == list(range(1,len(operations)+1))
    assert len({o['operation_id'] for o in operations}) == len(operations)
    versions={}
    for op in operations:
        versions[op['doc_id']]=versions.get(op['doc_id'],0)+1
        assert op['receipt']['doc_id'] == op['doc_id']
        assert op['receipt']['revision'] == versions[op['doc_id']]
    live = rows(runtime/'queries.jsonl')
    finals = [rows(runtime/f'final-{i}.jsonl') if (runtime/f'final-{i}.jsonl').exists() else [] for i in (0,1)]
    if not interrupted:assert len(finals[0]) == len(finals[1]) > 0
    for a,b in zip(*finals):
        for key in ('case','query_id','ids','scores'):
            assert a[key] == b[key], ('reopen',key)
        for key in ('lexical_ids','lexical_scores','dense_ids','dense_scores','generation','visible_seq'):
            assert a['stats'][key] == b['stats'][key], ('reopen branch',key)
    alignment=None
    if not unaligned_oracle and not interrupted:
        oracle_report=read(runtime/'oracle.json')
        assert oracle_report['metric']=='cosine-normalized-stored-f16'
        assert oracle_report['row_norm_accumulator']=='float64'
        assert oracle_report['dot_accumulator']=='float32'
        truth={(r['case'],r['query_id']):r for r in rows(runtime/'oracle.jsonl')}
        score_errors=[]
        for row in finals[0]+finals[1]:
            reference=truth[row['case'],row['query_id']]
            assert row['stats']['visible_seq']==reference['visible_seq']
            assert row['stats']['lexical_ids']==reference['lexical_ids']
            assert np.allclose(row['stats']['lexical_scores'],reference['lexical_scores'],rtol=1e-12,atol=1e-12)
            exact=dict(zip(reference['dense_ids'],reference['dense_scores']))
            score_errors.extend(abs(float(score)-exact[doc]) for doc,score in zip(
                row['stats']['dense_ids'],row['stats']['dense_scores']) if doc in exact)
        assert score_errors and max(score_errors)<=plan['oracle_score_absolute_tolerance']
        for reference in truth.values():
            assert rrf(reference['lexical_ids'],reference['dense_ids'])==(reference['ids'],reference['scores'])
        alignment=dict(metric=oracle_report['metric'],common_dense_scores_checked=len(score_errors),
                       maximum_absolute_error=max(score_errors),tolerance=plan['oracle_score_absolute_tolerance'],
                       oracle_rrf_recomputed=len(truth),lexical_ids_scores_match_raw_fts5=True,
                       note='Stored rows normalized in frozen oracle; common-score equivalence checked, exhaustive scan not rerun by this audit.')

    field_data = read(Path(plan['study'])/'fields.json')
    fields={}
    for item in field_data['fields']:
        def path(name):
            p=Path(item[name]);return p if p.is_absolute() else Path(plan['study'])/p
        fields[item['name']]=dict(
            values=np.memmap(path('path'),mode='r',dtype=item['dtype']),
            present=np.memmap(path('presence'),mode='r',dtype='u1'),
            mapping={code:label for label,code in field_data['category_maps'].get(item['name'],{}).items()})
    raw_cache={}
    def raw_metadata(doc):
        if doc not in raw_cache:
            meta={}
            for name,field in fields.items():
                if field['present'][doc]:
                    value=int(field['values'][doc])
                    if field['mapping']:
                        if value in field['mapping']:meta[name]=field['mapping'][value]
                    else:meta[name]=value
            raw_cache[doc]=meta
        return raw_cache[doc]
    snapshots={0:{}}
    def snapshot(seq):
        if seq not in snapshots:
            state={}
            for op in operations[:seq]:state[op['doc_id']]=op
            snapshots[seq]=state
        return snapshots[seq]
    epochs={};canaries=0;rrf_count=0;membership_checks=0
    for row in old+new:
        assert rrf(row['lexical_ids'],row['dense_ids']) == (row['ids'],row['scores'])
        rrf_count+=1
    for row in empty+live+finals[0]+finals[1]:
        st=row['stats'];seq=st['visible_seq'];generation=st['generation']
        assert 0 <= seq <= st['accepted_seq'] <= len(operations)
        assert st['text']['generation'] == generation
        assert epochs.setdefault(generation,seq) == seq
        state=snapshot(seq)
        assert rrf(st['lexical_ids'],st['dense_ids'],st['rank_constant']) == (row['ids'],row['scores'])
        rrf_count+=1
        for ids in (row['ids'],st['lexical_ids'],st['dense_ids']):
            assert len(ids) == len(set(ids)), 'duplicate ids'
            for doc in ids:
                op=state.get(doc)
                if op:
                    assert op['kind']=='upsert', ('deleted leaked',seq,doc)
                    meta=op['metadata']
                else:
                    assert 0<=doc<prep['documents'], ('not yet visible',seq,doc)
                    meta=raw_metadata(doc) if row['where'] else {}
                assert matches(row['where'],meta), ('metadata mismatch',seq,doc)
                membership_checks+=1
        if 'canary_document' in row:
            doc=row['canary_document'];op=state.get(doc)
            expected=bool(op and op['kind']=='upsert' and row['query_text'] in op['text'] and matches(row['where'],op['metadata']))
            assert (doc in st['lexical_ids'])==expected, ('canary',seq,doc)
            canaries+=1

    latest=snapshot(len(operations))
    c=sqlite3.connect(Path(plan['database']).as_uri()+'?mode=ro',uri=True,isolation_level=None)
    c.execute('PRAGMA cache_size=-4096');c.execute('PRAGMA mmap_size=0');c.execute('BEGIN')
    state=dict(c.execute('SELECT visible_seq,accepted_seq FROM live_state').fetchall())
    assert list(state.items())==[(len(operations),len(operations))]
    assert c.execute('SELECT pending FROM live_state').fetchone()==(0,)
    assert c.execute('SELECT count(*) FROM live_operations').fetchone()==(len(operations),)
    assert c.execute('SELECT count(*) FROM live_operations WHERE body IS NOT NULL OR '
                     'metadata IS NOT NULL OR vector IS NOT NULL').fetchone()==(0,)
    expected_shadows=set()
    for doc in latest:
        expected_shadows.update(c.execute('SELECT cell,pos FROM live_base_assignments WHERE doc_id=?',(doc,)))
    actual_shadows=set(c.execute('SELECT cell,pos FROM live_shadows'))
    assert actual_shadows == expected_shadows
    actual_delta={doc:bytes(payload) for doc,payload in c.execute('SELECT doc_id,vector FROM live_vectors')}
    expected_delta={doc for doc,op in latest.items() if op['kind']=='upsert'}
    assert set(actual_delta)==expected_delta
    for doc,op in latest.items():
        assert c.execute('SELECT accepted_revision,visible_revision,accepted_exists '
                         'FROM live_revisions WHERE doc_id=?',(doc,)).fetchone()==(
                             op['receipt']['revision'],op['receipt']['revision'],int(op['kind']=='upsert'))
        body=c.execute('SELECT body FROM documents WHERE id=?',(doc,)).fetchone()
        keys=[x[0] for x in c.execute('SELECT key FROM metadata WHERE doc_id=? ORDER BY key',(doc,))]
        ordered=list(c.execute('SELECT field,key FROM ordered_values WHERE doc_id=? ORDER BY field',(doc,)))
        if op['kind']=='delete':
            assert body is None and not keys and not ordered
        else:
            assert hashlib.sha256(actual_delta[doc]).hexdigest() == op['expected_vector_sha256']
            assert body==(op['text'],)
            expected_keys=sorted(v for key,value in op['metadata'].items() if key!='bench_published_at' for v in (key+':*',key+'='+value))
            expected_ordered=[('bench_published_at',(op['metadata']['bench_published_at']+(1<<63)).to_bytes(8,'big'))]
            assert keys==expected_keys and ordered==expected_ordered
    c.close()
    for file,sha in plan['frozen_sha256'].items():assert digest(file)==sha,('frozen',file)
    for file,expected in plan['immutable_sources'].items():
        s=Path(file).stat()
        assert expected==dict(device=s.st_dev,inode=s.st_ino,size=s.st_size,mtime_ns=s.st_mtime_ns),('immutable',file)
    artifact_names=['plan.json','summary.json','progress.json','baseline-old.jsonl','baseline-candidate.jsonl','empty-overlay.jsonl',
                    'operations.jsonl','queries.jsonl','oracle.jsonl','final-0.jsonl','final-1.jsonl','run.log']
    result=dict(kind='independent_live_integrity_audit',verified_integrity=True,
        entire_pilot_success=not interrupted,status='interrupted_failure' if interrupted else 'complete',
        final_stage_complete=not interrupted,completed_stages=progress.get('completed',[]),
        audited_at_utc=datetime.datetime.now(datetime.timezone.utc).isoformat(),runtime=str(runtime),phase=plan['phase'],
        cosine_recall_validated=False if unaligned_oracle or interrupted else None,
        oracle_metric_note=('Pilot oracle used normalized-query dot stored-f16, without f16 row renormalization. '
            'Its recall values are not evidence for engine cosine recall. Dedicated metrics audit owns quality.'
            if unaligned_oracle else 'Dedicated metrics audit owns dense metric alignment and quality.'),
        baseline_pairs=len(old),baseline_result_ids_scores_exact=True,baseline_work_io_counters_exact=True,
        baseline_allocation_differences=allocation_differences,empty_overlay_queries=len(empty),empty_overlay_exact=True,
        operations=len(operations),modified_ids=len(latest),live_queries=len(live),final_queries=sum(map(len,finals)),
        reopen_ids_scores_branches_epoch_exact=True if not interrupted else None,
        partial_reopen_pairs_checked=min(map(len,finals)),rrf_recomputed=rrf_count,metadata_membership_checks=membership_checks,
        canary_checks=canaries,observed_generation_to_watermark=epochs,raw_metadata_documents_read=len(raw_cache),
        persisted_shadow_assignments=len(actual_shadows),shadow_mapping_exact=True,delta_vectors=len(actual_delta),
        latest_payload_hashes_body_metadata_verified=True,all_accepted_published=True,
        latest_revisions_verified=True,published_journal_payloads_cleared=True,
        frozen_sources_verified=len(plan['frozen_sha256']),immutable_source_identities_verified=len(plan['immutable_sources']),
        resources_latency_freshness='Audited separately by protocol agent; no claims duplicated here.',
        native_oracle_alignment=alignment,
        evidence_sha256={name:digest(runtime/name) for name in artifact_names if (runtime/name).exists()})
    result['audit_script_sha256']=digest(__file__)
    if interrupted:
        failure_path=runtime/'failure-final.json'
        failure=read(failure_path)['error'] if failure_path.exists() else progress.get('error')
        result['failure_notes']=[failure,
            'Baseline/empty-overlay exactness, complete live watermark/payload checks and any partial final rows are audited; no complete reopen validation.']
        case_costs={}
        for row in live+finals[0]+finals[1]:
            target=case_costs.setdefault(row['case'],dict(total_ms_max=0,delta_ms_max=0,native_vector_ms_max=0,queries=0))
            target['queries']+=1;target['total_ms_max']=max(target['total_ms_max'],row['ms'])
            target['delta_ms_max']=max(target['delta_ms_max'],row['stats']['delta_ms'])
            target['native_vector_ms_max']=max(target['native_vector_ms_max'],row['stats']['vector']['total_ms'])
        result['observed_latency_by_case']=case_costs
    output.parent.mkdir(parents=True,exist_ok=True)
    output.write_text(json.dumps(result,indent=2,allow_nan=False)+'\n')
    print(json.dumps({k:result[k] for k in ('verified_integrity','operations','live_queries','final_queries','canary_checks','shadow_mapping_exact','cosine_recall_validated')}))


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('runtime',type=Path);p.add_argument('output',type=Path)
    p.add_argument('--unaligned-oracle',action='store_true');p.add_argument('--interrupted',action='store_true');a=p.parse_args()
    audit(a.runtime,a.output,a.unaligned_oracle,a.interrupted)
