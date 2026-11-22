"""Cheap evidence/censoring guards for the filtered benchmark, without services."""
import copy
import importlib.util
import json
from pathlib import Path
import sys

import pytest

HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE))
SPEC=importlib.util.spec_from_file_location('filtered_worker_test',HERE/'bench_filtered.py')
W=importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(W)


def observation(status='ok', quality=.98, milliseconds=50):
    return dict(query_id='q',status=status,ms=milliseconds,eligible_count=250,selectivity=.00025,
        resources=dict(rss_bytes=100,maxrss_bytes=150,**{'memory.peak':'250',
            'cgroup_memory_stat':{'file':50,'anon':100}}),
        rrf_recall_at_10=quality,dense_recall_at_10=.9,dense_recall_at_100=.8,
        api_and_fusion_ms=2,physical_read_bytes=4096,user_cpu_ms=10,system_cpu_ms=1,
        lexical_exact=True,fusion_exact=True,filter_exact=True,
        lexical={'ids':[1,2]},dense={'ids':[2,3]},
        stats=dict(text=dict(backend='block-max-wand-native',text_ms=20,filter_blocks=3),
            vector=dict(total_ms=28,stage1_bytes=100,stage2_bytes=200,rerank_bytes=300,
                        metadata=dict(metadata_bytes=40,eligible_cells=100,matched_assignments=25))))


def test_aggregate_all_successes_keeps_branch_timings_and_io():
    a=observation();b=observation(quality=1,milliseconds=70);b['query_id']='b'
    result=W.aggregate([a,b])
    assert result['completed']==2 and result['timeouts']==result['errors']==0
    assert result['latency_ms']['p50']==60
    assert result['all_queries_rrf_recall_at_10']['mean']==.99
    assert result['text_ms']['p50']==20 and result['vector_ms']['p50']==28
    assert result['cascade_read_bytes']['p50']==600
    assert result['metadata_counters']['metadata_bytes']['p50']==40
    assert result['lexical_backends']=={'block-max-wand-native':2}


@pytest.mark.parametrize('status',['timeout','error'])
def test_failure_is_zero_quality_and_censors_full_latency_even_with_stale_result_fields(status):
    a=observation(quality=1);b=observation(status=status,quality=1,milliseconds=10000);b['query_id']='b'
    result=W.aggregate([a,b])
    assert result['completed']==1 and result[status+'s']==1
    assert result['rrf_recall_at_10']['mean']==1
    assert result['all_queries_rrf_recall_at_10']['mean']==.5
    assert result['latency_ms']['p50'] is result['latency_ms']['p95'] is None
    assert result['completed_latency_ms']['p50']==50
    assert result['censored_elapsed_ms']['p50']==10000


def test_all_censored_is_never_an_exact_or_empty_success():
    rows=[observation(status='timeout',milliseconds=10000),observation(status='error',milliseconds=200)]
    rows[1]['query_id']='other'
    result=W.aggregate(rows)
    assert result['completed']==0 and result['timeouts']==result['errors']==1
    assert result['all_queries_rrf_recall_at_10']['mean']==0
    assert result['rrf_recall_at_10']['mean'] is None
    assert not result['lexical_all_exact'] and not result['fusion_all_exact'] and not result['filter_all_exact']
    assert result['query_rss_max']==100 and result['cgroup_peak']==250
    with pytest.raises(ValueError):W.aggregate([])


def configuration(tmp_path,quality=.99,completed=16,timeouts=0,errors=0):
    native,cascade=tmp_path/'native.so',tmp_path/'cascade.so'
    native.write_bytes(b'unit fixture native identity');cascade.write_bytes(b'unit fixture cascade identity')
    hashes=dict(native_sha256=W.B.digest(native),cascade_sha256=W.B.digest(cascade))
    study=tmp_path/'study';(study/'truth').mkdir(parents=True)
    for name in ('panel.json','cases.json','truth/reference.json'):
        (study/name).write_text(json.dumps({'fixture':name}))
    provenance=dict(study=str(study),panel_sha256=W.B.digest(study/'panel.json'),
        cases_sha256=W.B.digest(study/'cases.json'),truth_sha256=W.B.digest(study/'truth/reference.json'))
    report=dict(split='calibration',queries=16,case='cat1',probes=24576,source_unchanged=True,
        reference_sha256=provenance['truth_sha256'],
        result=dict(completed=completed,timeouts=timeouts,errors=errors,
                    all_queries_rrf_recall_at_10={'mean':quality}),**hashes)
    report_path=tmp_path/'calibration.json';report_path.write_text(json.dumps(report))
    selected=dict(probes=24576,pool=16000,rerank=2000,lexical_window=100,vector_window=100,
        rank_constant=60,top_k=10,target=.98,target_met=completed==16 and not timeouts and not errors and quality>=.98,
        calibration_quality=quality,calibration_report=str(report_path),calibration_report_sha256=W.B.digest(report_path))
    config=dict(complete=True,calibration_only=True,validation_searches=0,selections={'cat1':selected},**hashes,**provenance)
    path=tmp_path/'configuration.json';path.write_text(json.dumps(config))
    return path,native,cascade,config,report_path,report


@pytest.mark.parametrize('quality,completed,timeouts,errors',[(.99,16,0,0),(.95,16,0,0),(.9,15,1,0)])
def test_configuration_accepts_honestly_reported_met_or_unmet_calibration(tmp_path,quality,completed,timeouts,errors):
    path,native,cascade,config,_,_=configuration(tmp_path,quality,completed,timeouts,errors)
    assert W.checked_configuration(path,'cat1',24576,native,cascade,study=config['study'])==config['selections']['cat1']


@pytest.mark.parametrize('change',['validation','library','budget','quality','target','hash','split','case','source'])
def test_configuration_cannot_restate_or_tune_the_frozen_evidence(tmp_path,change):
    path,native,cascade,config,report_path,report=configuration(tmp_path)
    if change=='validation':config['validation_searches']=1
    elif change=='library':native.write_bytes(b'different binary')
    elif change=='budget':config['selections']['cat1']['rerank']=4000
    elif change=='quality':config['selections']['cat1']['calibration_quality']=1
    elif change=='target':config['selections']['cat1']['target_met']=False
    elif change=='hash':report_path.write_text('{}')
    else:
        report[{'split':'split','case':'case','source':'source_unchanged'}[change]]={'split':'validation','case':'date1','source':False}[change]
        report_path.write_text(json.dumps(report));config['selections']['cat1']['calibration_report_sha256']=W.B.digest(report_path)
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError):W.checked_configuration(path,'cat1',24576,native,cascade,study=config['study'])


@pytest.mark.parametrize('change',['study','panel','cases','truth','calibration_reference'])
def test_configuration_is_bound_to_the_current_study_and_reference(tmp_path,change):
    path,native,cascade,config,report_path,report=configuration(tmp_path)
    study=Path(config['study'])
    if change=='study':
        study=tmp_path/'other-study';study.mkdir()
    elif change=='calibration_reference':
        report['reference_sha256']='different filtered oracle'
        report_path.write_text(json.dumps(report))
        config['selections']['cat1']['calibration_report_sha256']=W.B.digest(report_path)
        path.write_text(json.dumps(config))
    else:
        target={'panel':'panel.json','cases':'cases.json','truth':'truth/reference.json'}[change]
        (study/target).write_text('{"different":true}')
    with pytest.raises(ValueError):
        W.checked_configuration(path,'cat1',24576,native,cascade,study=study)
