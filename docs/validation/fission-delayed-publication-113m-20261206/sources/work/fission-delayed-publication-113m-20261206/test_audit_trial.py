"""Synthetic independent-auditor controls: accept coherent clocks, reject faults."""
import importlib.util
import json
from pathlib import Path
import numpy as np
import pytest

SPEC=importlib.util.spec_from_file_location('delayed_audit_trial',Path(__file__).with_name('audit_trial.py'))
audit=importlib.util.module_from_spec(SPEC);SPEC.loader.exec_module(audit)


def put(path,value,lines=False):
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(''.join(json.dumps(x)+'\n' for x in value) if lines else json.dumps(value)+'\n')


@pytest.fixture
def coherent(tmp_path):
    run=tmp_path; t0=10_000_000_000;base=113_520_750
    cases=run/'cases.json';truth=run/'truth.npz'
    normalizer=run/'normalizer.fixture';normalizer.write_bytes(b'fixture only')
    put(cases,{'cases':[{'queries':[{'query_id':str(i)} for i in range(80)]}]})
    np.savez(truth,splits=np.array(['validation']*64+['calibration']*16),query_ids=np.array([str(i) for i in range(80)]))
    cfg={'corpus_count':base,'dim':1024,'insertions':1024,'rows_per_cycle':256,'cycles':4,
        'offered_rate':1000,'batch_size':256,'shared_cgroup':True,'memory_max':4_000_000_000,
        'protocol':{'fixed_query_nprobe':12288,'fixed_query_rerank':400},'cases':str(cases),'truth':str(truth),'normalizer_library':str(normalizer)}
    put(run/'config.json',cfg)
    put(run/'launch.json',{'config_sha256':audit.digest(run/'config.json'),'runner_source_hashes':{},'python_bindings':{},'input_hashes':{}})
    put(run/'launch-result.json',{'returncode':0,'properties':{'MainPID':'42','InvocationID':'fixture-invocation'}})
    put(run/'reader-ready.json',{'pid':43,'time_ns':t0-1})
    put(run/'clock.json',{'t0_ns':t0,'rate':1000,'insertions':1024})
    source=[{'path':str(run/f'source{i}'),'bytes':0,'inode':i} for i in range(9)]
    put(run/'source-identities-before.json',source);put(run/'source-identities-after.json',source)
    memory={'memory.max':4_000_000_000,'memory.peak':1_000_000_000,'memory.swap.max':0,'memory.swap.current':0,
        'memory.events':{'oom':0,'oom_kill':0,'oom_group_kill':0},'rss_peak_bytes':100_000_000}
    batch=[];mut=[];exports=[];transitions=[];queries=[];previous_end=None;first={}
    for i in range(4):
        due=t0+(i+1)*256_000_000
        batch.append({'sequence':i,'source_first':i*256,'count':256,'ids_first':base+i*256,
            'arrival_first_ns':t0+(i*256+1)*1_000_000,'arrival_last_ns':due,'start_ns':due,'ack_ns':due+1_000_000,
            'ack_ms':1,'snapshot':{'allocated_count':base+(i+1)*256,'journal_bytes':64+(i+1)*1_000_000-8}})
        for j in range(8):
            mut.append({'sequence':i*8+j+1,'operation':'metadata','time_ns':due+1_000_000,
                'start_ns':due+1_000_001,'ack_ns':due+1_000_002})
        mut.append({'operation':'idempotency_and_no_resurrection_check','id':base+i*256+2,
            'retry_id':base+i*256+2,'update_deleted_rejected':True})
    for g in range(1,6):
        inserted=(g-1)*256;journal=64+(g-1)*1_000_000
        activation=t0-2_000_000_000 if g==1 else t0+(g-1)*256_000_000+15_000_000
        exstart=activation-2_000_000
        native={'rc':0,'generation':g,'total_count':base+inserted,'journal_end':journal,'deleted':g-1,'requests':inserted,
            'journal_prefix_reused':0,'journal_bytes_copied':journal,'code_source_bytes_read':4096,'code_bytes':4096,
            'code_bytes_written':4096,'writer_lock_held_ns':200,'total_ns':400,'call_start_ns':exstart,'call_end_ns':exstart+500}
        m={'generation':g,'cycle':g-1,'insertions':inserted,'mutation_events':8*(g-1),'native':native,
            'writer_stats':{'journal_bytes':journal,'deleted_count':g-1,'fission':{'pending_cells':0,'preparing':0}},
            'drain_started_ns':exstart-1000,'drain_ended_ns':exstart-500,'completed_ns':exstart+1000,'memory':memory}
        path=run/'generations'/f'g{g:04d}.json';put(path,m);sha=audit.digest(path)
        exports.append({'generation':g,'manifest':str(path),'manifest_sha256':sha,'insertions':inserted,'mutation_events':8*(g-1)})
        loaded={'readonly':1,'prepared_loads':1,'fission_replay_records':0,'fission_rebuild_calls':0,
            **{k:native[k] for k in ('generation','total_count','journal_end','deleted','requests')}}
        transitions.append({'event':'loaded','generation':g,'time_ns':activation-1000,'native':loaded,
            'live_rows_bytes_after_open':inserted*4096,'memory':memory})
        transitions.append({'event':'activated','generation':g,'time_ns':activation,'old_generation':g-1 if g>1 else None,
            'old_bank_closed_ns':activation+1,'memory':memory})
        snapshot={'count':base+inserted,'journal_bytes':journal,'deleted_count':g-1,'filter_cardinality':100}
        for ordinal in range(64):
            start=activation+ordinal*1_000_000+100;end=start+999_900;seq=len(queries)
            queries.append({'sequence':seq,'generation':g,'manifest_sha256':sha,'start_ns':start,'end_ns':end,
                'total_ms':.9999,'ordinal':ordinal,'query_id':str(ordinal),'ids':list(range(10)),
                'scores':[1-i*.01 for i in range(10)],'stats':{'snapshot':snapshot},
                'generation_activation_ns':activation,'response_gap_ms':0 if previous_end is None else (end-previous_end)/1e6})
            previous_end=end
            if ordinal==0:
                first[g]={'generation':g,'manifest_sha256':sha,'visible_insertions':inserted,'visible_mutation_events':8*(g-1),
                    'time_ns':end,'query_start_ns':start,'sequence':seq}
                put(run/f'first-response-{g:04d}.json',first[g])
    for name,value in [('batches',batch),('mutations',mut),('exports',exports),('reader-transitions',transitions),('queries',queries),('backlog',[])]:put(run/f'{name}.jsonl',value,True)
    final=first[5]['time_ns'];elapsed=(final-t0)/1e9
    put(run/'report.json',{'clock_t0_ns':t0,'final_first_response_ns':final,'vectors_per_second_including_final_publication_drain':1024/elapsed,
        'query_latency_in_offered_to_final_visibility_interval':{'p95_ms':.9999},'memory':memory})
    put(run/'reader-report.json',{'status':'complete','memory':memory})
    put(run/'observations'/'runtime.json',{'cgroup_pids':[42,43],'properties':{'InvocationID':'fixture-invocation'},'memory':memory})
    oracle_files={};audited=[]
    for g in range(1,6):
        op=run/'oracle'/f'g{g:04d}-oracle.json'
        put(op,{'generation':g,'count':base+(g-1)*256,'journal_end':64+(g-1)*1_000_000,'deleted':g-1,'requests':(g-1)*256,
            'oracles':{str(i):{'ids':list(range(10)),'scores':[1-j*.01 for j in range(10)],'eligible_count':100,'boundary_gap':.01} for i in range(64)}})
        oracle_files[str(op)]=audit.digest(op)
    for q in queries:
        audited.append({'sequence':q['sequence'],'generation':q['generation'],'ordinal':q['ordinal'],'recall10':1.,
            'oracle_ids':list(range(10)),'eligible_count':100,'boundary_gap':.01,'numeric_boundary_ambiguous':False,
            'raw_ids_scores_validated':True,'in_offered_to_final_visibility_interval':t0<=q['start_ns']<=final})
    ap=run/'oracle'/'audited-queries.jsonl';put(ap,audited,True)
    jp=run/'oracle'/'journal-audit.json'
    journal={'status':'pass','finaljournal_sha256':'fixture-journal','insertions':1024,'records':1048,'updates':8,
        'metadata_replacements':8,'unique_deletes':8,'repeat_deletes':8,'mutation_calls':32,'vectors_checked':1032,'journal_bytes':4_000_064}
    for flag in ('all_record_checksums','all_route_previous_chains','all_metadata_exact','all_idempotency_tokens_and_payloads_exact',
        'all_ack_boundaries_exact','all_generation_prefix_hashes_exact','all_inputs_read_only','writer_excluded_by_shared_directory_and_journal_locks'):
        journal[flag]=True
    put(jp,journal)
    put(run/'oracle-audit.json',{'status':'pass','raw_queries_sha256':audit.digest(run/'queries.jsonl'),
        'finaljournal_sha256':'fixture-journal','total_query_count':320,'generations_coverage':list(range(1,6)),
        'per_generation':{str(g):{'queries':64,'recall10':1.} for g in range(1,6)},'audited_queries_path':str(ap),
        'audited_queries_sha256':audit.digest(ap),'journal_audit_path':str(jp),'journal_audit_sha256':audit.digest(jp),
        'oracle_files':oracle_files,'input_hashes':{str(p):audit.digest(p) for p in (run/'config.json',run/'batches.jsonl',run/'mutations.jsonl',truth,cases,normalizer)},
        'auditor_sha256':audit.digest(Path(audit.__file__).with_name('offline_oracle.py')),
        'all_raw_ids_scores_validated':True,'all_snapshot_cardinalities_exact':True,'maximum_returned_score_error':0.,
        'recall10_all':1.,'recall10_offered_to_final_visibility':1.,'recall10_equal_query_offered_to_final_visibility':1.})
    put(run/'final-unit.json',{'MainPID':'0','SubState':'exited','Result':'success','ExecMainStatus':'0','MemoryMax':'4000000000','MemorySwapMax':'0','InvocationID':'fixture-invocation','memory':memory})
    return run


def test_coherent_fixture_passes_and_recomputes_freshness(coherent):
    r=audit.run_audit(coherent)
    assert r['status']=='pass',r['failures']
    s=r['summary'];assert s['offered_insertions']==s['published_insertions']==1024
    assert s['cycle_ack_catchup_within2s'] and s['freshness_at_most900s']
    assert s['first_visibility_from_arrival_seconds']['max']==pytest.approx(.271)
    assert s['vectors_per_second_including_final_publication_drain']<1000


@pytest.mark.parametrize('fault,needle',[
    ('clock_reset','independent clock'),('ack_before_offer','timestamp order'),
    ('mixed_snapshot','mixed query snapshot'),('rebuild','reader performed Fission'),
    ('bank_reused','bank reused before close'),('oom','OOM'),
    ('source_changed','immutable source identities changed'),('wrong_rate','reported visible throughput'),
    ('invocation','unit invocation changed'),('late_oom','OOM'),('late_peak','cgrouppeak'),
    ('unexpected_pid','unexpected process in measured cgroup')])
def test_rejects_misleading_or_incoherent_evidence(coherent,fault,needle):
    if fault in ('clock_reset','ack_before_offer'):
        p=coherent/'batches.jsonl';rows=[json.loads(x) for x in p.read_text().splitlines()]
        if fault=='clock_reset':rows[1]['arrival_last_ns']+=10_000_000
        else:rows[1]['start_ns']-=2_000_000
        put(p,rows,True)
    elif fault=='mixed_snapshot':
        p=coherent/'queries.jsonl';rows=[json.loads(x) for x in p.read_text().splitlines()]
        rows[70]['stats']['snapshot']['journal_bytes']+=1;put(p,rows,True)
    elif fault in ('rebuild','bank_reused','oom'):
        p=coherent/'reader-transitions.jsonl';rows=[json.loads(x) for x in p.read_text().splitlines()]
        if fault=='rebuild':rows[4]['native']['fission_rebuild_calls']=1
        elif fault=='bank_reused':rows[3]['old_bank_closed_ns']+=1_000_000_000
        else:rows[4]['memory']['memory.events']['oom']=1
        put(p,rows,True)
    elif fault=='unexpected_pid':
        p=coherent/'observations'/'runtime.json';v=json.loads(p.read_text());v['cgroup_pids'].append(44);put(p,v)
    elif fault in ('invocation','late_oom','late_peak'):
        p=coherent/'final-unit.json';v=json.loads(p.read_text())
        if fault=='invocation':v['InvocationID']='replacement-invocation'
        elif fault=='late_oom':v['memory']['memory.events']['oom_kill']=1
        else:v['memory']['memory.peak']=4_000_000_001
        put(p,v)
    elif fault=='source_changed':
        p=coherent/'source-identities-after.json';v=json.loads(p.read_text());v[0]['bytes']=1;put(p,v)
    else:
        p=coherent/'report.json';v=json.loads(p.read_text());v['vectors_per_second_including_final_publication_drain']=2000;put(p,v)
    r=audit.run_audit(coherent)
    assert r['status']=='fail' and any(needle in x for x in r['failures']),r


def test_missing_oracle_never_becomes_pass(coherent):
    (coherent/'oracle-audit.json').unlink()
    r=audit.run_audit(coherent)
    assert r['status']=='incomplete' and str(coherent/'oracle-audit.json') in r['missing']


@pytest.mark.parametrize('fault,needle',[
    ('raw_hash','oracle raw query SHA'),('faked_recall','oracle aggregate'),
    ('generation_missing','exact oracle file coverage'),('omitted_records','oracle physical record coverage'),
    ('false_validation','oracle raw numerical checks'),('query_evidence_tamper','oracle query proof SHA')])
def test_authenticates_oracle_evidence(coherent,fault,needle):
    path=coherent/'oracle-audit.json';value=json.loads(path.read_text())
    if fault=='raw_hash':value['raw_queries_sha256']='bad'
    elif fault=='faked_recall':value['recall10_all']=.9
    elif fault=='generation_missing':value['oracle_files'].pop(next(iter(value['oracle_files'])))
    elif fault=='false_validation':value['all_raw_ids_scores_validated']=False
    elif fault=='omitted_records':
        jp=Path(value['journal_audit_path']);j=json.loads(jp.read_text());j['records']-=1;put(jp,j)
        value['journal_audit_sha256']=audit.digest(jp)
    else:
        ap=Path(value['audited_queries_path']);rows=[json.loads(line) for line in ap.read_text().splitlines()]
        rows[0]['recall10']=.9;put(ap,rows,True)
    put(path,value)
    result=audit.run_audit(coherent)
    assert result['status']=='fail' and any(needle in x for x in result['failures']),result


def test_terminal_systemd_peak_keeps_missing_counters_explicit(coherent):
    p=coherent/'final-unit.json';v=json.loads(p.read_text());old=v.pop('memory')
    v.update(MemoryPeak='1000000000',memory={},progress={'memory':old});put(p,v)
    result=audit.run_audit(coherent)
    assert result['status']=='pass',result['failures']
    assert result['summary']['terminal_memory_events_available'] is False
    assert any('terminal memory.events' in item for item in result['limitations'])


def test_stale_progress_cannot_substitute_terminal_peak(coherent):
    p=coherent/'final-unit.json';v=json.loads(p.read_text());old=v.pop('memory')
    v.update(memory={},progress={'memory':old});put(p,v)
    result=audit.run_audit(coherent)
    assert result['status']=='fail' and 'missing full-unit memory peak evidence' in result['failures']


@pytest.fixture
def coherent_v2(coherent):
    run=coherent;cfg=json.loads((run/'config.json').read_text())
    cfg.update(writer_checkpoint_each_publication=True,runner_entrypoint='run_v2.py');put(run/'config.json',cfg)
    launch=json.loads((run/'launch.json').read_text());launch['config_sha256']=audit.digest(run/'config.json');put(run/'launch.json',launch)
    exports=[json.loads(line) for line in (run/'exports.jsonl').read_text().splitlines()]
    queries=[json.loads(line) for line in (run/'queries.jsonl').read_text().splitlines()]
    for e in exports:
        g=e['generation'];p=Path(e['manifest']);m=json.loads(p.read_text());n=m['native'];ws=m['writer_stats']
        ws.update(allocated_count=n['total_count'],active_count=n['total_count']-n['deleted'],idempotency_records=n['requests'])
        ws['fission'].update(cells=g,splits=g-1,rewritten=256*(g-1),records=258*(g-1),largest_cell=256,arena_bytes=4096,max_cells=300000)
        identities={'live.log':{'device':1,'inode':17,'bytes':n['journal_end']},'fission.codes':{'device':1,'inode':18,'bytes':4096}}
        start=m['drain_ended_ns']+10;end=start+100
        cp={'generation':g,'cycle':g-1,'started_ns':start,'ended_ns':end,'wall_seconds':(end-start)/1e9,
            'before':ws,'after':ws,'inputs':identities,'outputs':identities,'source_state_sha256':'a'*64,
            'header':[0x314e4f4953534946,2,7,1,17,n['journal_end'],1,18,1024,2048,300000,g,1,g-1,256*(g-1),258*(g-1)],
            'included_in_offered_clock':g>1,'memory':m['memory']}
        cp_path=run/f'writer-checkpoint-{g:04d}.json';put(cp_path,cp)
        ref={'path':str(cp_path),'sha256':audit.digest(cp_path),'wall_seconds':cp['wall_seconds']}
        m['writer_checkpoint']=ref;put(p,m);e['writer_checkpoint']=ref;e['manifest_sha256']=audit.digest(p)
        frp=run/f'first-response-{g:04d}.json';fr=json.loads(frp.read_text());fr['manifest_sha256']=e['manifest_sha256'];put(frp,fr)
        for q in queries:
            if q['generation']==g:q['manifest_sha256']=e['manifest_sha256']
    put(run/'exports.jsonl',exports,True);put(run/'queries.jsonl',queries,True)
    op=run/'oracle-audit.json';o=json.loads(op.read_text())
    o['raw_queries_sha256']=audit.digest(run/'queries.jsonl');o['input_hashes'][str(run/'config.json')]=audit.digest(run/'config.json');put(op,o)
    report=json.loads((run/'report.json').read_text())
    put(run/'terminal-memory.json',{'time_ns':report['final_first_response_ns']+1,'writer_closed':True,'reader_exited':True,'sources_closed':True,'memory':report['memory']})
    return run


def test_v2_checkpoint_and_terminal_memory_accounted(coherent_v2):
    result=audit.run_audit(coherent_v2)
    assert result['status']=='pass',result['failures']
    assert len(result['summary']['writer_checkpoint_intervals'])==5
    assert result['summary']['writer_checkpoint_seconds_inside_offered_clock']==pytest.approx(4e-7)
    assert result['summary']['post_close_memory_events_available']


@pytest.mark.parametrize('fault,needle',[
    ('excluded_cost','checkpoint included in fixed clock'),('wrong_binding','checkpoint source bindings'),
    ('logical_change','checkpoint logical mutation'),('late_oom','OOM'),('not_closed','v2 post-close cleanup completion')])
def test_rejects_v2_checkpoint_or_close_fault(coherent_v2,fault,needle):
    run=coherent_v2
    if fault in ('late_oom','not_closed'):
        p=run/'terminal-memory.json';v=json.loads(p.read_text())
        if fault=='late_oom':v['memory']['memory.events']['oom']=1
        else:v['writer_closed']=False
        put(p,v)
    else:
        p=run/'writer-checkpoint-0002.json';v=json.loads(p.read_text())
        if fault=='excluded_cost':v['included_in_offered_clock']=False
        elif fault=='wrong_binding':v['header'][4]+=1
        else:v['after']['active_count']+=1
        put(p,v)
    result=audit.run_audit(run)
    assert result['status']=='fail' and any(needle in x for x in result['failures']),result
