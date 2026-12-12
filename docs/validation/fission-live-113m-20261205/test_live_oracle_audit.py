"""Synthetic trace checks only: no corpus, native index, or GPU is opened."""
import json
from pathlib import Path
import sys

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import live_oracle as audit


def install_fixture(monkeypatch, tmp_path, corruption=None):
    base, target, dim = 1024, 131072, 8
    unit = audit.Normalizer()(np.ones((1,dim),dtype=np.float32))[0]
    q = audit.Normalizer()(np.ones((1,dim),dtype=np.float32),query=True)[0]
    score = float(q.astype(np.float64) @ unit.astype(np.float64))
    truth = dict(normalized_queries=np.tile(q,(80,1)),
        ids=np.tile(np.arange(100,dtype=np.uint32),(1,80,1)),
        scores=np.full((1,80,100),score,dtype=np.float64),
        eligible_counts=np.full((1,80),100,dtype=np.uint64),
        query_ids=np.array(['q'+str(i) for i in range(80)]),
        splits=np.array(['calibration']*16+['validation']*64))
    cases = [dict(query_id='q'+str(i),id='predicate'+str(i%2),
                  where={'bench_group2':'g0','published_at':{'gte':1,'lt':2}}) for i in range(80)]
    truth_file = tmp_path/'truth-placeholder'
    truth_file.write_bytes(b'synthetic trace unit test, not a measured oracle')
    config = dict(initial_plan={'live_insertions':target},corpus_count=base,dim=dim,truth=str(truth_file))
    monkeypatch.setattr(audit,'CONFIG',config)
    monkeypatch.setattr(audit,'WORK',tmp_path)
    monkeypatch.setattr(audit,'workload',lambda:(truth,cases))
    monkeypatch.setattr(audit,'limits',lambda:{'synthetic_test':True})

    class Sources:
        def metadata(self,first,count=1):
            if count == target:
                return [{'bench_group2':'g0'}]*count  # No eligible live additions in this fixture.
            return [{'bench_group2':'g0','published_at':1}]*count
        def vectors(self,first,count):
            return np.ones((count,dim),dtype=np.float32)
        def close(self): pass
    class Index:
        count=base+target
        deleted_count=0
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def get_vector(self,doc):
            raise AssertionError('No eligible live vector should be loaded in this fixture')
    monkeypatch.setattr(audit,'Sources',Sources)
    monkeypatch.setattr(audit,'open_index',Index)
    directory = tmp_path/'ingestion'
    directory.mkdir()
    ledger = [dict(operation='insert_batch',source_first=i*256,count=256,ids_first=base+i*256,
                   allocated_count=base+(i+1)*256,journal_bytes=64+(i+1)*100,
                   ack_ms=1.0,ack_monotonic=float(i+1)) for i in range(512)]
    rows = []
    for sequence in range(256):
        ordinal = 16+sequence%64
        boundary = min(sequence*2+1,512)
        rows.append(dict(sequence=sequence,repeat=sequence//64,ordinal=ordinal,
            query_id='q'+str(ordinal),predicate=cases[ordinal]['id'],
            writer_active_at_start=sequence<128,total_ms=10.0,
            ids=list(range(10)),scores=[score]*10,
            stats={'snapshot':dict(count=base+boundary*256,journal_bytes=64+boundary*100,
                                   deleted_count=0,filter_cardinality=100)}))
    if corruption == 'sequence': rows[65]['sequence']=64
    if corruption == 'query_id': rows[3]['query_id']='wrong'
    if corruption == 'ordinal': rows[3]['ordinal']=16
    if corruption == 'scores': rows[3]['scores'].pop()
    if corruption == 'journal': rows[3]['stats']['snapshot']['journal_bytes']+=1
    if corruption == 'ack': ledger[3]['allocated_count']-=256
    if corruption == 'short': rows=rows[:192]
    if corruption == 'distinct_during':
        for row in rows: row['writer_active_at_start']=row['sequence']<63
    if corruption == 'writer_restart': rows[200]['writer_active_at_start']=True
    (directory/'batches.jsonl').write_text(''.join(json.dumps(row)+'\n' for row in ledger))
    (directory/'queries.jsonl').write_text(''.join(json.dumps(row)+'\n' for row in rows))
    return directory


def test_complete_snapshot_trace(monkeypatch,tmp_path):
    directory = install_fixture(monkeypatch,tmp_path)
    audit.build_and_audit()
    result = json.loads((directory/'audit.json').read_text())
    assert result['queries'] == 256
    assert result['distinct_validation_queries_during_ingestion'] == 64
    assert result['acknowledged_batches'] == 512
    assert result['snapshot_boundaries_available'] == 513
    assert result['recall10_all'] == 1.0


@pytest.mark.parametrize('corruption',[
    'sequence','query_id','ordinal','scores','journal','ack','short','distinct_during','writer_restart'])
def test_reject_incomplete_or_inconsistent_trace(monkeypatch,tmp_path,corruption):
    directory = install_fixture(monkeypatch,tmp_path,corruption)
    with pytest.raises(AssertionError):
        audit.build_and_audit()
    assert not (directory/'audit.json').exists()
