"""Pure lossless A/B guards, without corpus, benchmark services or GPU work."""
import copy
import importlib.util
import json
from pathlib import Path
import sys

import pytest

HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE))
SPEC=importlib.util.spec_from_file_location('filter_ab_controller_test',HERE/'measure_filter_ab.py')
M=importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(M)


def selections():
    return {case:dict(validate=True,probes=49152 if case in ('date01','cat_and_date') else 24576,
        pool=16000,rerank=2000,lexical_window=100,vector_window=100,rank_constant=60,top_k=10)
        for case in M.M.CASES}


def test_schedule_replays_frozen_budgets_and_abba_in_both_regimes():
    chosen=selections()
    rows=M.schedule(chosen,'validation',M.M.CASES)
    assert len(rows)==48 and len({row['name'] for row in rows})==48
    for case in M.M.CASES:
        for regime in ('retained','evicted'):
            selected=[r for r in rows if r['case']==case and r['regime']==regime]
            assert [r['variant'] for r in selected]==['baseline','candidate','candidate','baseline']
            assert all(all(r[k]==v for k,v in chosen[case].items() if k!='validate') for r in selected)
    assert len(M.schedule(chosen,'pilot',M.M.CASES))==24
    assert len(M.schedule(chosen,'pilot',('unfiltered','cat1','cat_and_date')))==12


@pytest.mark.parametrize('cases',[(),('cat1','cat1'),('unknown',)])
def test_schedule_rejects_silent_case_changes(cases):
    with pytest.raises(ValueError):M.schedule(selections(),'validation',cases)


def test_schedule_does_not_silently_validate_a_rejected_case():
    choices=selections();choices['cat1']['validate']=False
    with pytest.raises(ValueError,match='rejected'):M.schedule(choices,'validation',M.M.CASES)


def observation():
    return dict(query_id='123',where={'date':{'gte':123}},eligible_count=50,selectivity=.01,
        probes=24576,split='validation',status='ok',
        lexical=dict(ids=[1,3],scores=[1.0,.5]),dense=dict(ids=[3,1],scores=[.9,.8]),
        rrf=dict(ids=[1,3],scores=[.01,.01]),dense_recall_at_10=.9,dense_recall_at_100=.8,
        rrf_recall_at_10=1.0,stats=dict(text={'text_ms':100,'filter_blocks':100},
            vector={'total_ms':50,'stage1_bytes':4096,'stage2_bytes':8192,'rerank_bytes':16384,
                    'candidates':50,'metadata':{'decode_ms':3,'metadata_ns':5000,'eligible_cells':100}}))


def test_exactness_compares_ids_scores_and_vector_work_but_not_timing_or_lexical_algorithm():
    old=observation();new=copy.deepcopy(old)
    new['stats']['text']={'text_ms':1,'filter_blocks':0,'filter_bitmap_bytes':125000}
    new['stats']['vector']['total_ms']=20
    new['stats']['vector']['metadata']['decode_ms']=1
    new['stats']['vector']['metadata']['metadata_ns']=1000
    M.compare_rows(old,new)


@pytest.mark.parametrize('mutation',[
    'where','probes','split','query_id','eligible_count','selectivity','timeout',
    'lexical_ids','lexical_scores','dense_ids','dense_scores','rrf_ids','rrf_scores',
    'dense_recall_at_10','dense_recall_at_100','rrf_recall_at_10','candidates','bytes','metadata'])
def test_lossless_comparison_rejects_quality_or_work_changes(mutation):
    old=observation();new=copy.deepcopy(old)
    if mutation in ('where','probes','split','query_id','eligible_count','selectivity'):
        new[mutation]='changed'
    elif mutation=='timeout':new['status']='timeout'
    elif mutation in ('dense_recall_at_10','dense_recall_at_100','rrf_recall_at_10'):new[mutation]=.7
    elif mutation=='candidates':new['stats']['vector']['candidates']+=1
    elif mutation=='bytes':new['stats']['vector']['stage1_bytes']*=2
    elif mutation=='metadata':new['stats']['vector']['metadata']['eligible_cells']+=1
    else:
        branch,key=mutation.split('_');new[branch][key][0]+=1
    with pytest.raises(ValueError):M.compare_rows(old,new)


def test_frozen_source_snapshot_verification_detects_source_binary_and_manifest_changes(tmp_path):
    source=tmp_path/'input.json';source.write_text('{}')
    native=tmp_path/'native.so';native.write_bytes(b'binary')
    module=tmp_path/'source.py';module.write_text('x=1\n')
    cascade=tmp_path/'cascade.so';cascade.write_bytes(b'vector')
    plan=dict(source={str(source):M.M.identity(source)},frozen_sha256={str(source):M.M.digest(source)},
        variants={'baseline':dict(root=str(tmp_path),native_library=str(native),native_sha256=M.M.digest(native),
                                 source_sha256={'source.py':M.M.digest(module)})},
        cascade_library=str(cascade),cascade_sha256=M.M.digest(cascade))
    M.verify(plan)
    for path in (source,native,module,cascade):
        old=path.read_bytes();path.write_bytes(old+b'x')
        with pytest.raises(RuntimeError):M.verify(plan)
        path.write_bytes(old)
        # Restoring bytes intentionally changes mtime, so restore the identity
        # in this unit fixture; real runs reject any observed source rewrite.
        plan['source'][str(source)]=M.M.identity(source)


def test_historical_snapshot_overlay_keeps_provenance_and_checks_archived_hash(tmp_path,monkeypatch):
    root=tmp_path/'root';old=tmp_path/'old'
    for directory in ('scripts/fissiondb','experiments/residual_cascade','experiments/lexical_cascade','src'):
        (root/directory).mkdir(parents=True)
    path=root/'scripts/fissiondb/text.py';path.write_text('new code\n')
    (root/'src/text_bmw_native.c').write_text('kernel\n')
    historical=old/'scripts/fissiondb/text.py';historical.parent.mkdir(parents=True);historical.write_text('old code\n')
    (old/'manifest.json').write_text(json.dumps({'original_sha256':{str(path):M.M.digest(historical)}}))
    monkeypatch.setattr(M,'ROOT',root)
    hashes,origins=M.snapshot_tree(tmp_path/'snapshot',old)
    assert (tmp_path/'snapshot/scripts/fissiondb/text.py').read_text()=='old code\n'
    assert hashes['scripts/fissiondb/text.py']==M.M.digest(historical)
    assert origins['scripts/fissiondb/text.py']==str(historical)
    historical.write_text('tampered\n')
    with pytest.raises(ValueError,match='Historical source'):
        M.snapshot_tree(tmp_path/'bad-snapshot',old)
