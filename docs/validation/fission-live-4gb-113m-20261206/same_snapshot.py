"""One read-only child of the post-CRUD exact-mask equivalence comparison.

Compare 64 frozen validation queries and the exact 24 captured CRUD self-query
vectors on the same final overlay. These are diagnostics, not latency measures.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import time
import numpy as np
from measure import CONFIG,WORK,Sources,limits,open_index,workload
from mutation_audit import State
from mutations import Audit
from ann_crud import last_live_version,logical_counters
from mask import stats as mask_stats
from routing import stats as routing_stats

HERE=Path(__file__).resolve().parent


def sha(path):
    out=hashlib.sha256()
    with Path(path).open('rb') as stream:
        while block:=stream.read(1024*1024):out.update(block)
    return out.hexdigest()


def publish(path,value):
    with path.open('x') as out:
        json.dump(value,out,indent=2,allow_nan=False);out.write('\n');out.flush();os.fsync(out.fileno())


def run(mode):
    enabled=mode=='masked';output=HERE/'same-snapshot'/mode;output.mkdir(exist_ok=False)
    assert WORK==HERE/'runs/run2-graph-mask' and CONFIG['memory_max']==4_000_000_000
    assert CONFIG['query_context_memory_bytes']==1_000_000_000
    limits()
    prior=json.loads((WORK/'ann-crud/report.json').read_text());assert prior['status']=='pass'
    expected=json.loads((WORK/'mutations/expected-final.json').read_text())['index']
    initial=json.loads((WORK/'mutations/initial.json').read_text())
    truth,cases=workload();validation=list(map(int,np.flatnonzero(truth['splits']=='validation')))
    assert len(validation)==64
    trace=[json.loads(line) for line in (WORK/'ann-crud/queries.jsonl').read_text().splitlines()]
    assert len(trace)==24 and len({row['target_id'] for row in trace})==24
    inputs=[Path(CONFIG['truth']),Path(CONFIG['cases']),WORK/'ann-crud/queries.jsonl',WORK/'ann-crud/report.json',
        WORK/'mutations/ledger.jsonl',WORK/'mutations/ready.json',WORK/'mutations/initial.json',
        WORK/'mutations/expected-final.json',WORK/'live-oracle.npz']
    hashes={str(p):sha(p) for p in inputs}
    ready=json.loads((WORK/'mutations/ready.json').read_text())
    assert hashes[str(WORK/'mutations/ledger.jsonl')]==ready['ledger_sha256']
    journal=Path(CONFIG['live'])/'live.log';journal_before=sha(journal)
    assert journal_before==prior['journal_sha256']
    sources=Sources();rows=[]
    try:
        audit=Audit(initial,sources,truth,cases)
        for line in (WORK/'mutations/ledger.jsonl').read_text().splitlines():audit.add(json.loads(line))
        epoch=len(audit.records)
        selected=[]
        for ordinal in validation:
            selected.append({'kind':'validation','ordinal':ordinal,'query_id':str(truth['query_ids'][ordinal]),
                'where':cases[ordinal]['where'],'top_k':10,'vector':truth['queries'][ordinal]})
        for source in trace:
            doc=source['target_id'];current=audit.ledger.at(doc,epoch)
            represented=current if current is not None else last_live_version(audit,doc,epoch)
            assert source['vector_revision']==represented.vector_revision
            vector=np.asarray(audit.vector(doc,represented),dtype=np.float32)
            assert hashlib.sha256(vector.tobytes()).hexdigest()==source['query_vector_sha256']
            selected.append({'kind':'crud_self','target_id':doc,'predicate_ordinal':source['predicate_ordinal'],
                'where':source['where'],'top_k':100,'vector':vector,'vector_revision':source['vector_revision'],
                'purpose':source['purpose'],'query_vector_sha256':source['query_vector_sha256']})
        assert len(selected)==88
        with open_index(prepare_routing=False) as index:
            before=index.stats()
            assert logical_counters(before)==logical_counters(expected)
            assert before['fission']['preparing']==before['fission']['pending_cells']==0
            route_before=routing_stats(index)
            assert route_before['build_calls']==route_before['rows']==0
            with index.context(nprobe=12288,rerank=400,threads=1,memory_bytes=1_000_000_000) as query, \
                    (output/'queries.jsonl').open('x') as raw:
                query.residual_io(direct=True)
                for sequence,item in enumerate(selected):
                    vector=np.ascontiguousarray(item['vector'],dtype=np.float32)
                    ids,scores,stats=query.search(vector,top_k=item['top_k'],where=item['where'])
                    mask=mask_stats(query,enabled)
                    assert stats['snapshot']['count']==expected['allocated_count']
                    assert stats['snapshot']['journal_bytes']==expected['journal_bytes']
                    assert stats['snapshot']['deleted_count']==expected['deleted_count']
                    assert stats['snapshot']['filter_cardinality']>4096
                    assert len(ids)==item['top_k'] and len(set(map(int,ids)))==len(ids)
                    assert np.isfinite(scores).all()
                    if enabled:
                        assert mask['mask_queries']==sequence+1 and mask['mask_checked_entries']>0
                        assert mask['roaring_checked_entries']==mask['unfiltered_queries']==0
                    row={key:value for key,value in item.items() if key!='vector'}
                    row.update(sequence=sequence,query_vector_sha256=hashlib.sha256(vector.tobytes()).hexdigest(),
                        ids=list(map(int,ids)),scores=list(map(float,scores)),
                        score_float32_bits=list(map(int,np.asarray(scores,dtype='<f4').view('<u4'))),
                        snapshot=stats['snapshot'],entries=stats['entries'],bytes=stats['bytes'],probes=stats['probes'],
                        frozen_filter_mask_stats=mask)
                    raw.write(json.dumps(row,allow_nan=False)+'\n');raw.flush();rows.append(row)
                os.fsync(raw.fileno())
            after=index.stats();route_after=routing_stats(index)
            assert logical_counters(after)==logical_counters(before)
            assert route_after==route_before
            assert after['fission']['preparing']==after['fission']['pending_cells']==0
        journal_after=sha(journal)
        assert journal_before==journal_after
        assert hashes=={str(p):sha(p) for p in inputs}
        report={'status':'pass','mode':mode,'scope':'Same final snapshot; no inserts, updates, deletes, pack or graph build; diagnostic only',
            'validation_queries':64,'crud_self_queries':24,'queries':len(rows),'native_library':os.environ['FISSIONDB_ANCHOR_LIBRARY'],
            'native_library_sha256':sha(os.environ['FISSIONDB_ANCHOR_LIBRARY']),
            'logical_counters_before':logical_counters(before),'logical_counters_after':logical_counters(after),
            'journal_sha256_before':journal_before,'journal_sha256_after':journal_after,'journal_unchanged':True,
            'routing_before':route_before,'routing_after':route_after,'graph_builds':0,
            'mask_stats_final':rows[-1]['frozen_filter_mask_stats'],'memory':limits(),
            'source_hashes_before_and_after':hashes,'raw_sha256':sha(output/'queries.jsonl'),
            'served_latency_claim':False,'recall_claim':False,'opening_may_write_only_derived_state':True}
        publish(output/'report.json',report);print(json.dumps(report),flush=True)
    finally:sources.close()

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('mode',choices=('unmasked','masked'));args=parser.parse_args()
    try:run(args.mode)
    except BaseException as exc:
        directory=HERE/'same-snapshot'/args.mode
        if directory.exists():publish(directory/'failure.json',{'error':repr(exc),'memory':limits()})
        raise
