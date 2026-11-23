"""Protocol tests: no corpus copy, no benchmark, no native compilation."""
from pathlib import Path
import sys
import copy

import numpy as np
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parent))
import bench_live_hybrid as W


def fixtures():
    panel=[dict(id='q',query='real query',vector=np.ones(1024,dtype='f4'))]
    predicates={'date1':{'q':{W.DATE:{'gte':100,'lt':200}}},
                'cat1':{'q':{W.GROUP100:'g44'}},'cat_and_date':{'q':{W.GROUP2:'g0',W.DATE:{'gte':100,'lt':200}}}}
    return panel,predicates


def test_finite_stream_has_insert_update_delete_and_boundary_transitions():
    panel,predicates=fixtures()
    rows=[W.workload_operation(i,panel,predicates,[7,8],100) for i in range(20)]
    assert len({r['operation_id'] for r in rows})==20
    assert [r['kind'] for r in rows[:10]]==['upsert','upsert','upsert','upsert','delete','upsert','upsert','upsert','delete','upsert']
    assert rows[19]['kind']=='delete'
    assert {r['metadata'][W.DATE] for r in rows}=={99,100,199,200}
    assert max(r['doc_id'] for r in rows)==107
    assert rows[0]['doc_id']==rows[5]['doc_id']
    assert rows[1]['doc_id']==rows[8]['doc_id']
    assert all(r['canary_token'] in r['text'] for r in rows)


def test_partial_timer_and_full6000_operation_budget():
    segments,tail=W.schedules('pilot')
    assert segments[0]==(65.0,3,195) and segments[0][2]<256 and segments[0][0]>60
    assert sum(s[0] for s in segments)==90 and tail==0
    segments,tail=W.schedules('validation')
    assert sum(s[2] for s in segments)+tail==6000 and 0<tail<256
    assert sum(s[0] for s in segments)==300
    with pytest.raises(ValueError):W.schedules('other')


@pytest.mark.parametrize('value,expected',[(99,False),(100,True),(199,True),(200,False)])
def test_date_oracle_preserves_half_open_boundaries(value,expected):
    assert W.metadata_matches({W.DATE:{'gte':100,'lt':200}},{W.DATE:value}) is expected
    assert not W.metadata_matches({W.DATE:{'gte':100}}, {})


def test_topk_retains_deterministic_id_ties_across_chunks():
    ids=np.array([],dtype='i8');scores=np.array([],dtype='f4')
    ids,scores=W.merged_top(ids,scores,np.array([8,6,4]),np.array([1.,1.,1.],dtype='f4'),2)
    ids,scores=W.merged_top(ids,scores,np.array([2,7]),np.array([1.,2.],dtype='f4'),2)
    assert ids.tolist()==[7,2] and scores.tolist()==[2.,1.]


def test_state_replay_uses_returned_watermark_not_latest_ack():
    ops=[dict(doc_id=3,kind='upsert',metadata={'a':'old'},receipt={'sequence':1}),
         dict(doc_id=3,kind='delete',receipt={'sequence':2})]
    assert W.state_at(ops,1)[3]['kind']=='upsert'
    assert W.state_at(ops,2)[3]['kind']=='delete'
    assert W.state_at(ops,0)=={}


def test_snapshot_replay_rejects_deleted_old_metadata_and_mixed_epoch():
    ops=[dict(doc_id=101,kind='upsert',metadata={W.GROUP2:'g0'},text='canary',receipt={'sequence':1}),
         dict(doc_id=101,kind='delete',receipt={'sequence':2})]
    row=dict(ids=[101],where={W.GROUP2:'g0'},canary_document=101,query_text='canary',
        stats=dict(visible_seq=1,accepted_seq=2,generation=4,text={'generation':4},lexical_ids=[101],dense_ids=[101]))
    assert W.coherent(row,ops,{},100)
    bad=copy.deepcopy(row);bad['stats']['visible_seq']=2
    with pytest.raises(ValueError,match='Deleted'):W.coherent(bad,ops,{},100)
    bad=copy.deepcopy(row);bad['where'][W.GROUP2]='g1'
    with pytest.raises(ValueError,match='old-metadata'):W.coherent(bad,ops,{},100)
    bad=copy.deepcopy(row);bad['stats']['text']['generation']=3
    with pytest.raises(ValueError,match='different generations'):W.coherent(bad,ops,{},100)
    bad=copy.deepcopy(row);bad['stats']['lexical_ids']=[]
    with pytest.raises(ValueError,match='Canary'):W.coherent(bad,ops,{},100)


def test_distribution_retains_first_cold_maximum():
    result=W.distribution([1000,1,2,3])
    assert result['maximum']==1000 and result['count']==4 and result['mean']==251.5
    assert result['p99']>result['p95']>result['p50']


def test_native_counter_regression_check_ignores_times_only():
    vector={key:1 for key in ('stage1_reads','stage1_bytes','stage1_scored','stage2_reads','stage2_bytes','stage2_scored','rerank_reads','rerank_bytes')}
    vector.update(total_ms=12,owned_bytes=100,metadata={key:2 for key in ('metadata_reads','metadata_bytes','eligible_cells','matched_assignments','decoded_assignments')})
    other=copy.deepcopy(vector);other['total_ms']=50
    assert W.algorithm_counts(vector)==W.algorithm_counts(other)
    other['stage1_reads']=2
    assert W.algorithm_counts(vector)!=W.algorithm_counts(other)


def test_numpy_raw_rankings_are_converted_before_exact_baseline_comparison():
    left={'ids':[3,7],'scores':[.1,.2],'dense_ids':np.array([3,7],dtype=np.uint32),
          'dense_scores':np.array([.5,.4],dtype=np.float32),'stats':{'bytes':np.uint64(64)}}
    right=copy.deepcopy(left)
    a,b=map(W.plain,(left,right))
    assert all(a[key]==b[key] for key in a)
    assert isinstance(a['dense_ids'],list) and isinstance(a['stats']['bytes'],int)
    right['dense_ids'][0]=8
    assert W.plain(right)['dense_ids']!=a['dense_ids']


def test_cosine_oracle_normalizes_stored_f16_rows_not_only_query():
    vectors=np.zeros((3,1024),dtype='<f2')
    vectors[:,:2]=[[1,1],[2,2],[1,0]]
    query=np.zeros((1,1024),dtype='f4');query[0,0]=1
    raw=(query@vectors.astype('f4').T)[0]
    cosine=(W.unit_rows(query)@W.unit_rows(vectors,row_epsilon=1e-9).T)[0]
    assert np.argmax(raw)==1 and np.argmax(cosine)==2
    assert cosine[0]==cosine[1]
    assert np.allclose(cosine,[2**-.5,2**-.5,1],rtol=0,atol=1e-7)
    assert np.all(W.unit_rows(np.zeros((1,1024),dtype='f4'),row_epsilon=1e-9)==0)
    with pytest.raises(ValueError,match='Zero query'):W.unit_rows(np.zeros((1,1024),dtype='f4'))
    with pytest.raises(ValueError,match='Finite'):W.unit_rows(np.full((1,1024),np.inf))


def test_independent_cosine_matches_prebuilt_native_f16_helper():
    import ctypes as C
    import os
    path=os.environ.get('FISSION_TEST_CASCADE_LIBRARY')
    if not path:pytest.skip('Optional prebuilt native library; no implicit compilation')
    library=C.CDLL(path);fn=library.sc_score_f16_batch
    fn.argtypes=[C.c_void_p,C.c_void_p,C.c_uint32,C.c_void_p];fn.restype=C.c_int
    rng=np.random.default_rng(17711)
    vector=rng.normal(size=1024).astype('f4')
    rows=rng.normal(size=(64,1024)).astype('<f2')
    rows*=np.linspace(.1,2,64,dtype='f2')[:,None]
    rows[0]=0;rows[1]=vector.astype('f2');rows[2]=rows[1]*2
    native=np.zeros(64,dtype='f4')
    assert fn(vector.ctypes.data,rows.ctypes.data,len(rows),native.ctypes.data)==0
    exact=(W.unit_rows(vector.reshape(1,-1))@W.unit_rows(rows,row_epsilon=1e-9).T)[0]
    assert np.max(np.abs(native-exact))<1e-6


def test_empty_overlay_guard_catches_gross_regression_without_tuning():
    baseline={('date1',str(i)):dict(ms=100+i) for i in range(8)}
    empty=[dict(case='date1',query_id=str(i),ms=120+i) for i in range(8)]
    result=W.empty_overlay_guard(empty,baseline,3)
    assert result['verified'] and result['cases']['date1']['queries']==8
    assert result['cases']['date1']['static_ms']['count']==8
    empty[0]['ms']=9999  # Retain the cold maximum, don't censor its observation.
    result=W.empty_overlay_guard(empty,baseline,3)
    assert result['verified'] and result['cases']['date1']['empty_live_ms']['maximum']==9999
    for row in empty:row['ms']=8000
    result=W.empty_overlay_guard(empty,baseline,3)
    assert not result['verified'] and result['cases']['date1']['median_ratio']>70
    assert baseline[('date1','0')]['ms']==100


def test_final_supplement_preserves_sources_gt_inputs_and_original_failure(tmp_path,monkeypatch):
    import json
    import measure_live_hybrid as M
    original=tmp_path/'pilot';original.mkdir();frozen=original/'source';frozen.mkdir()
    database=original/'text.db';database.write_bytes(b'private SQLite placeholder')
    old=dict(output=str(original),source_root=str(frozen),database=str(database),
        oracle_metric='cosine-normalized-stored-f16',oracle_score_absolute_tolerance=1e-6)
    plan=original/'plan.json';plan.write_text(json.dumps(old));original_plan=plan.read_bytes()
    (original/'progress.json').write_text(json.dumps(dict(state='failed',completed=['baseline','live','oracle'])))
    failure=original/'failure-final.json';failure.write_text(json.dumps(dict(error='RuntimeError Native/independent cosine score difference exceeds declared float32 tolerance')))
    original_failure=failure.read_bytes()
    for name in ('operations.jsonl','oracle.jsonl','oracle.json','live.json'):(original/name).write_text('{"fixture":true}\n')
    monkeypatch.setattr(M,'verify',lambda value:None)
    output=original/'final-supplement';M.prepare_final_supplement(plan,output)
    new=json.loads((output/'plan.json').read_text())
    assert sorted(key for key in old if old[key]!=new[key])==['oracle_score_absolute_tolerance','output']
    assert new['source_root']==old['source_root'] and new['oracle_score_absolute_tolerance']==5e-6
    assert plan.read_bytes()==original_plan and failure.read_bytes()==original_failure
    assert (output/'oracle.jsonl').read_bytes()==(original/'oracle.jsonl').read_bytes()
    assert json.loads((output/'supplement.json').read_text())['no_ingestion_replay']
    with pytest.raises(FileExistsError):M.prepare_final_supplement(plan,output)
