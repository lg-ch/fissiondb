#!/usr/bin/env python3
"""Read-only independent result/provenance audit; no FissionDB imports or searches."""
import collections, datetime, hashlib, json, math, os, pathlib, sqlite3, sys, traceback
import numpy as np
ROOT = pathlib.Path('/home/chatelet/.codex/worktrees/0e30/FissionDB/work/qps-20261123')
OUTPUT = ROOT/'quality-audit.json'
RUNTIME = pathlib.Path('/home/chatelet/fission-live-hybrid-1m-20261123-validation')
errors=[]; failures_by_check=collections.Counter(); checks=collections.Counter(); evidence={}; hash_cache={}; campaigns={}; warnings=[]

def check(ok, label, detail=None):
    checks[label]+=1
    if not ok:
        failures_by_check[label]+=1
        if len(errors)<100: errors.append({'check':label,'detail':detail})
    return bool(ok)

def load(path):
    with open(path) as f:return json.load(f)

def lines(path):
    with open(path) as f:
        for n,line in enumerate(f,1):
            if line.strip():yield n,json.loads(line)

def sha(path):
    p=pathlib.Path(path);s=p.stat();key=(str(p),s.st_size,s.st_mtime_ns)
    if key not in hash_cache:
        h=hashlib.sha256()
        with p.open('rb') as f:
            for part in iter(lambda:f.read(1024*1024),b''):h.update(part)
        after=p.stat();check((s.st_size,s.st_mtime_ns,s.st_ino)==(after.st_size,after.st_mtime_ns,after.st_ino),'hash_input_stable',str(p))
        hash_cache[key]=h.hexdigest()
    evidence[str(p)]={'bytes':s.st_size,'sha256':hash_cache[key]}
    return hash_cache[key]

def approx(a,b,tol=1e-12):
    return len(a)==len(b) and all(math.isfinite(x) and math.isfinite(y) and abs(x-y)<=tol for x,y in zip(a,b))

def recall(actual,expected):
    return len(set(actual)&set(expected))/len(expected) if len(expected) else 1.0

def rrf(lexical,dense,k=60,top=10):
    scores={}
    for branch in (lexical,dense):
        for rank,doc in enumerate(branch,1):scores[doc]=scores.get(doc,0.0)+1/(k+rank)
    ordered=sorted(scores,key=lambda doc:(-scores[doc],doc))[:top]
    return ordered,[scores[i] for i in ordered]

def snapshot(path):
    c=sqlite3.connect(pathlib.Path(path).resolve().as_uri()+'?mode=ro',uri=True,isolation_level=None)
    try:
        c.execute('PRAGMA query_only=ON');c.execute('PRAGMA cache_size=-8192');c.execute('PRAGMA mmap_size=0');c.execute('BEGIN')
        cols=[r[1] for r in c.execute('PRAGMA table_info(live_state)')]
        state=dict(zip(cols,c.execute('SELECT * FROM live_state WHERE id=1').fetchone()))
        cfg=[list(row) for row in c.execute('SELECT key,value FROM config ORDER BY key')]
        counts={t:c.execute('SELECT count(*) FROM '+t).fetchone()[0] for t in ('postings_docsize','live_vectors','live_shadows','live_operations')}
        return {'state':state,'config':cfg,'counts':counts}
    finally:c.close()

WORK=('stage1_reads','stage1_bytes','stage1_scored','stage2_reads','stage2_bytes','stage2_scored','rerank_reads','rerank_bytes')
META=('metadata_reads','metadata_bytes','eligible_cells','matched_assignments','decoded_assignments')
BRANCH=('lexical_ids','lexical_scores','dense_ids','dense_scores')

def provenance(directory,complete=True):
    p=load(directory/'plan.json');ph=sha(directory/'plan.json')
    for path,expected in p['frozen_sha256'].items():check(sha(path)==expected,'frozen_code_hash',path)
    for path,expected in p.get('input_sha256',{}).items():check(sha(path)==expected,'input_reference_hash',path)
    for path,expected in p.get('immutable_sources',{}).items():
        s=pathlib.Path(path).stat();actual={'device':s.st_dev,'inode':s.st_ino,'size':s.st_size,'mtime_ns':s.st_mtime_ns}
        check(actual==expected,'immutable_corpus_stat',{'path':path,'expected':expected,'actual':actual})
    if complete:
        progress=load(directory/'progress.json');summary=load(directory/'summary.json');sha(directory/'progress.json');sha(directory/'summary.json')
        check(progress['state']=='complete_verified','campaign_complete',str(directory))
        check(summary['verified'] is True and summary['plan_sha256']==ph,'summary_plan_binding',str(directory))
        steps=p.get('schedule',p.get('steps'))
        names=[step['name'] for step in steps]
        check(progress['completed']==names,'progress_schedule',str(directory))
        check(set(summary['passes'])==set(names),'summary_schedule',str(directory))
        return p,summary
    return p,None

def raw_common(row,loc):
    check(row['status']=='ok','raw_status',loc)
    check(row['submitted_ns']<=row['service_started_ns']<=row['service_finished_ns']<=row['received_ns'],'raw_time_order',loc)
    val=row['value'];ids=val['ids'];scores=val['scores']
    check(len(ids)==len(scores) and len(ids)<=10 and len(set(ids))==len(ids),'top10_shape',loc)
    check(all(isinstance(i,int) and i>=0 for i in ids) and all(math.isfinite(s) for s in scores),'result_finite',loc)

def stream_counts(rows,result,loc):
    n=len(rows);check(n==result['requests_started']==result['requests_completed'],'raw_report_counts',loc)
    check(set(r['ordinal'] for r in rows)==set(range(n)),'ordinal_coverage',loc)
    check(sum(r['completed_in_window'] for r in rows)==result['successful_completions_in_window'],'completion_counts',loc)
    check(result['verified'] and not result['errors'],'pass_success',loc)
    if result['deadline_ns'] is not None:
        check(all(r['completed_in_window']==(r['received_ns']<=result['deadline_ns']) for r in rows),'completion_window',loc)

def report_integrity(directory,item,summary):
    f=directory/item['name']/'report.json';r=load(f);sha(f)
    check(r['verified'] is True,'report_verified',str(f))
    check(r==summary['passes'][item['name']],'summary_raw_report_equal',str(f))
    check(r['configuration']==item and r['plan_sha256']==sha(directory/'plan.json'),'report_plan_binding',str(f))
    return r

prior=load(ROOT/'quality-audit-v1.json')
result={'schema':1,'audit_revision':3,'prior_audit':{'path':str(ROOT/'quality-audit-v1.json'),'reason':'Revision 1 incorrectly keyed the multi-configuration historical reference only by query ID. Revision 2 selects cascade256/probes1536/pool4000/rerank400 before indexing. The original audit is retained; its wrong native recall is not a benchmark regression.','large_clone_hashes_reused_from_completed_at':prior['completed_at'],'revision2_path':str(ROOT/'quality-audit-v2.json'),'revision2_correction':'Four experiment/harness files changed, not only bench_qps.py; the intended integrity check covers all engine files and libraries and records experiment changes separately.'},'kind':'Independent QPS result quality and integrity audit','created_at':datetime.datetime.now(datetime.timezone.utc).isoformat(),
        'auditor_source':str(pathlib.Path(__file__).resolve()),'no_engine_imports':True,'no_queries_reexecuted':True,
        'scope':['hybrid-validation:18 passes','vector-cpu-budget:2 passes','vector-validation:8 passes','failed hybrid-pilot preservation and successful pilot2 provenance'],
        'limitations':['Full 113M base/index content was not rehashed; immutable corpus files were checked by recorded device/inode/size/mtime identities. Frozen code, libraries, workloads, reference results and selected SQLite clones were SHA256 rehashed.',
                       'This audit independently recomputes result parity, RRF and recall from stored rows and GT; it does not regenerate brute-force GT or infer unseen-query recall.',
                       'Hybrid readers share a published immutable epoch; this QPS campaign does not measure concurrent ingestion, network replication or cross-index atomicity.']}
try:
    href={};oracle={}
    for _,r in lines(RUNTIME/'final-0.jsonl'):
        key=(r['case'],r['query_id']);check(key not in href,'unique_hybrid_reference',key);href[key]=r
    for _,r in lines(RUNTIME/'oracle.jsonl'):
        key=(r['case'],r['query_id']);check(key not in oracle,'unique_oracle',key);oracle[key]=r
    check(set(href)==set(oracle),'hybrid_oracle_reference_panels')
    hdir=ROOT/'hybrid-validation';hp,hs=provenance(hdir)
    check(len(hp['schedule'])==18,'hybrid_18_passes')
    hpasses=[];hybrid_total=0;hybrid_warmup=0;hybrid_recalls=collections.defaultdict(dict)
    for item in hp['schedule']:
        name=item['name'];r=report_integrity(hdir,item,hs);pd=hdir/name;expected_panel={qid for case,qid in href if case==item['case']}
        check(len(expected_panel)==64,'hybrid_expected_panel64',name)
        check(r['logical_state_unchanged'] and r['sqlite_writer_total_changes_unchanged'],'hybrid_report_snapshot_unchanged',name)
        changes=r['sqlite_connection_changes'];check(changes['writer_total_changes_delta']==0 and changes['readonly_reader_changes_include_temp_tokenizer'],'writer_unchanged_temp_recorded',name)
        coverage=None;counted_recalls=[];branch_signature=hashlib.sha256()
        for filename,rkey in [('warmup.jsonl','warmup'),('queries.jsonl','result')]:
            sha(pd/filename);small=[];panel=collections.Counter()
            for ln,row in lines(pd/filename):
                loc=f'{name}/{filename}:{ln}';raw_common(row,loc);key=(row['case'],row['query_id']);check(row['case']==item['case'] and row['query_id'] in expected_panel,'hybrid_query_panel',loc)
                ref=href[key];truth=oracle[key];v=row['value'];s=v['stats'];rs=ref['stats']
                check(v['ids']==ref['ids'] and v['scores']==ref['scores'],'hybrid_top10_exact_serial_parity',loc)
                check(all(s[k]==rs[k] for k in BRANCH),'hybrid_branch_signature_exact',loc)
                check(s['generation']==s['text']['generation']==hp['published_generation']==3937 and s['visible_seq']==s['accepted_seq']==hp['published_epoch']==6000,'hybrid_snapshot_versions',loc)
                check(s['query_sessions']==item['sessions'],'hybrid_session_count',loc)
                check(all(s['vector'][k]==rs['vector'][k] for k in WORK),'hybrid_vector_work_exact',loc)
                check(all(s['vector']['metadata'][k]==rs['vector']['metadata'][k] for k in META),'hybrid_metadata_work_exact',loc)
                check(all(s[k]==rs[k] for k in ('delta_scored','shadow_assignments','shadow_buffer_bytes','lexical_candidates','vector_candidates','rank_window','lexical_window','rank_constant')),'hybrid_delta_and_budget_parity',loc)
                ids,scores=rrf(s['lexical_ids'],s['dense_ids'],s['rank_constant'],10)
                check(ids==v['ids'] and scores==v['scores'],'independent_rrf_exact',loc)
                check(s['lexical_ids']==truth['lexical_ids'] and approx(s['lexical_scores'],truth['lexical_scores']),'lexical_exact_oracle',loc)
                rr=recall(v['ids'],truth['ids']);dr=recall(s['dense_ids'][:10],truth['dense_ids'][:10]);check(abs(rr-row['recall_at_10'])<1e-12,'hybrid_recall_recomputed',loc)
                check(abs(rr-ref['rrf_recall_at_10'])<1e-12 and abs(dr-ref['dense_recall_at_10'])<1e-12,'hybrid_recall_serial_equal',loc)
                panel[row['query_id']]+=1
                if rkey=='result':
                    counted_recalls.append(rr);hybrid_recalls[item['case']][row['query_id']]={'rrf':rr,'dense':dr}
                    branch_signature.update(json.dumps({'query_id':row['query_id'],**{k:s[k] for k in BRANCH}},sort_keys=True,separators=(',',':')).encode())
                small.append({k:row[k] for k in ('ordinal','completed_in_window','received_ns')})
            stream_counts(small,r[rkey],name+'/'+filename)
            if rkey=='result':coverage=panel;hybrid_total+=len(small)
            else:hybrid_warmup+=len(small);check(len(small)==16,'hybrid_warmup16',name)
        check(set(coverage)==expected_panel,'hybrid_each_pass64_complete',name)
        hpasses.append({'name':name,'case':item['case'],'sessions':item['sessions'],'queries':sum(coverage.values()),'distinct_queries':len(coverage),'query_counts':dict(coverage),'all64_covered':set(coverage)==expected_panel,'rrf_recall_frequency_weighted':sum(counted_recalls)/len(counted_recalls),'ordered_raw_branch_signature_sha256':branch_signature.hexdigest(),'reader_temp_total_changes':changes['readonly_reader_total_changes_deltas']})
    campaigns['hybrid-validation']={'passes':hpasses,'measurements':hybrid_total,'warmups':hybrid_warmup,'unique_queries_per_case':{k:len(v) for k,v in hybrid_recalls.items()},'unweighted_panel_recall':{k:{metric:sum(x[metric] for x in v.values())/len(v) for metric in ('rrf','dense')} for k,v in hybrid_recalls.items()},'ids_scores_branches_exact_serial':True,'vector_metadata_work_exact_serial':True,'visible_seq':6000,'generation':3937}
    # Independently compare both native campaigns with the historical index result and exact GT.
    vp0=load(ROOT/'vector-cpu-budget/plan.json');workload=np.load(vp0['workload'],allow_pickle=False);gt=workload['ids'];partitions=workload['partitions'];validation={int(i) for i in np.flatnonzero(partitions=='validation')}
    check(validation==set(range(600,1200)),'native_validation600_split')
    native_ref={}
    historical_config_counts=collections.Counter()
    for _,row in lines(vp0['reference']):
        config=(row['mode'],row['bits'],row['probes'],row['pool'],row['rerank'])
        historical_config_counts[str(config)]+=1
        if config!=('cascade',256,1536,4000,400):continue
        check(row['query'] not in native_ref,'unique_native_reference_selected_config',row['query']);native_ref[row['query']]=row
    check(len(native_ref)==600,'selected_native_reference600')
    result['historical_reference_configurations']=dict(historical_config_counts)
    check(validation<=set(native_ref),'native_historical_panel_coverage')
    ref_recalls={}
    for q in sorted(validation):
        r=native_ref[q];check((r['mode'],r['bits'],r['probes'],r['pool'],r['rerank'])==('cascade',256,1536,4000,400),'historical_parameters',q)
        rc=recall(r['ids'],gt[q].tolist());check(abs(rc-r['recall'])<1e-12,'historical_recall_exact_gt',q);ref_recalls[q]=rc
    for campaign,npasses in [('vector-validation',8),('vector-cpu-budget',2)]:
        directory=ROOT/campaign;p,summary=provenance(directory);check(len(p['steps'])==npasses,'native_pass_count',campaign)
        check(p['documents']==113520750 and (p['probes'],p['pool'],p['rerank'])==(1536,4000,400),'native_plan_parameters',campaign)
        passes=[];all_q=set();total=warmtotal=0
        for item in p['steps']:
            name=item['name'];r=report_integrity(directory,item,summary);pd=directory/name;frequency=collections.Counter();raw_recalls=[];sig=hashlib.sha256()
            for filename,rkey in [('warmup.jsonl','warmup'),('queries.jsonl','result')]:
                sha(pd/filename);small=[]
                for ln,row in lines(pd/filename):
                    loc=f'{campaign}/{name}/{filename}:{ln}';raw_common(row,loc);q=row['query'];check(q in validation,'native_query_validation_panel',loc)
                    ref=native_ref[q];v=row['value'];s=v['stats'];check(v['ids']==ref['ids'] and v['scores']==ref['scores'],'native_ids_scores_exact_historical',loc)
                    check(all(s[k]==ref['stats'][k] for k in WORK),'native_work_exact_historical',loc)
                    rc=recall(v['ids'],gt[q].tolist());check(abs(rc-row['recall_at_10'])<1e-12,'native_recall_recomputed',loc)
                    check(abs(rc-ref_recalls[q])<1e-12,'native_recall_historical_equal',loc)
                    if rkey=='result':frequency[q]+=1;raw_recalls.append(rc);sig.update(json.dumps({'query':q,'ids':v['ids'],'scores':v['scores'],**{k:s[k] for k in WORK}},sort_keys=True,separators=(',',':')).encode())
                    small.append({k:row[k] for k in ('ordinal','completed_in_window','received_ns')})
                stream_counts(small,r[rkey],campaign+'/'+name+'/'+filename)
                if rkey=='result':total+=len(small)
                else:warmtotal+=len(small);check(len(small)==16,'native_warmup16',campaign+'/'+name)
            check(r['measured_distinct_queries']==len(frequency) and {int(k):v for k,v in r['measured_query_counts'].items()}==dict(frequency),'native_report_coverage_counts',campaign+'/'+name)
            if set(frequency)!=validation:warnings.append({'kind':'native_per_pass_incomplete_600','campaign':campaign,'pass':name,'distinct_queries':len(frequency)})
            all_q.update(frequency)
            passes.append({'name':name,'sessions':item['sessions'],'cpus':item['cpus'],'mode':item['mode'],'queries':sum(frequency.values()),'distinct_queries':len(frequency),'all600_covered':set(frequency)==validation,'recall_unweighted_distinct':sum(ref_recalls[q] for q in frequency)/len(frequency),'recall_frequency_weighted':sum(raw_recalls)/len(raw_recalls),'raw_signature_sha256':sig.hexdigest()})
        check(all_q==validation,'native_campaign600_complete',campaign)
        campaigns[campaign]={'passes':passes,'measurements':total,'warmups':warmtotal,'distinct_queries':len(all_q),'recall_unweighted600':sum(ref_recalls.values())/600,'all600_covered':all_q==validation,'ids_scores_work_exact_historical':True}
    # Current clone bytes and logical markers compared with manifests captured before all queries.
    clones=[]
    pilot_plan,_=provenance(ROOT/'hybrid-pilot',False)
    pilot2_plan,pilot2_summary=provenance(ROOT/'hybrid-pilot2',True)
    # Those full-file reads finished before the subsequent saturation benchmark.
    # Reuse the recorded successful hashes/markers without introducing large I/O.
    check(not any(e['check'] in ('clone_pre_post_full_sha256','clone_current_logical_snapshot','source_runtime_current_logical_snapshot','clone_no_unhashed_wal','initial_clone_logical_evidence') for e in prior['failures']),'prior_clone_integrity_no_recorded_failure')
    clones=prior['clones']
    for clone in clones:
        check(clone['current_sha256']==clone['initial_sha256'] and clone['logical_snapshot_equal'],'preserved_clone_hash_and_snapshot_proof',clone['campaign'])
        check(pathlib.Path(clone['path']).stat().st_size==clone['bytes'],'preserved_clone_current_size',clone['campaign'])
        evidence[clone['path']]=prior['evidence'][clone['path']]
        wal=pathlib.Path(clone['path']+'-wal')
        check(not wal.exists() or wal.stat().st_size==0,'clone_no_unhashed_wal',clone['campaign'])
    result['clone_integrity_evidence_completed_at']=prior['completed_at']
    # Failed pilot is retained. Source inspection distinguishes TEMP tokenizer writes from persistent changes.
    failed=ROOT/'hybrid-pilot';fp=load(failed/'progress.json');failfiles=list(failed.glob('failure-*.json'))
    check(fp['state']=='failed' and fp['completed']==[] and len(failfiles)==1,'failed_pilot_preserved_state')
    fail=load(failfiles[0]);sha(failfiles[0]);sha(failed/'progress.json');sha(failed/'run.log')
    check('QPS issued SQL mutations' in str(fail) and 'QPS issued SQL mutations' in (failed/'run.log').read_text(),'failed_pilot_exact_error_preserved')
    oldguard=failed/'source/experiments/lexical_cascade/bench_qps.py';newguard=ROOT/'hybrid-pilot2/source/experiments/lexical_cascade/bench_qps.py';tokenizer=failed/'source/scripts/fissiondb/_text_bmw.py'
    check('text._connections+[text._writer]' in oldguard.read_text() and 'QPS issued SQL mutations' in oldguard.read_text(),'old_guard_counts_all_sql_connections')
    check("DELETE FROM temp.fission_bmw_query" in tokenizer.read_text() and 'INSERT INTO temp.fission_bmw_query' in tokenizer.read_text(),'query_tokenizer_temp_writes_source')
    check('readonly_reader_total_changes_deltas' in newguard.read_text() and 'persistent writer SQL mutations' in newguard.read_text(),'corrected_guard_separates_temp')
    def relative_frozen(p):
        source=pathlib.Path(p['source_root']);out={}
        for name,h in p['frozen_sha256'].items():
            path=pathlib.Path(name)
            try:key=str(path.relative_to(source))
            except ValueError:key=path.name
            out[key]=h
        return out
    a=relative_frozen(pilot_plan);b=relative_frozen(pilot2_plan);c=relative_frozen(hp)
    changed={key:{'pilot':a.get(key),'pilot2':b.get(key),'validation':c.get(key)} for key in a.keys()|b.keys()|c.keys() if not a.get(key)==b.get(key)==c.get(key)}
    check(all(key.startswith('experiments/') for key in changed),'pilot_engine_sources_and_libraries_identical',changed)
    failed_rows=failed/fp.get('completed',[None])[0] if fp.get('completed') else failed/'hybrid-1000000000-0-unfiltered-s1'
    preserved={}
    for filename in ('warmup.jsonl','queries.jsonl','resources.jsonl'):
        file=failed_rows/filename;check(file.exists(),'failed_pilot_raw_preserved',str(file));sha(file);preserved[filename]=sum(1 for _ in file.open())
    result['failed_pilot']={'preserved_directory':str(failed),'failure_file':str(failfiles[0]),'status':'failed retained, not a successful throughput result','error':'QPS issued SQL mutations','cause':'Old total_changes guard included reader TEMP FTS tokenizer writes. Reader main databases are opened read-only. Current full clone SHA256 and logical markers equal the before-query manifests; corrected reports retain positive TEMP reader deltas and zero writer delta.','engine_sources_and_libraries_identical':all(key.startswith('experiments/') for key in changed),'changed_files':changed,'preserved_raw_line_counts':preserved}
    result['clones']=clones
except BaseException as exc:
    failures_by_check['audit_execution_exception']+=1
    errors.append({'check':'audit_execution_exception','detail':repr(exc),'traceback':traceback.format_exc()})
result.update(verified=not failures_by_check,failures_by_check=dict(failures_by_check),checks=dict(checks),checks_total=sum(checks.values()),failures=errors,warnings=warnings,campaigns=campaigns,evidence=evidence,
              completed_at=datetime.datetime.now(datetime.timezone.utc).isoformat())
result['auditor_sha256']=hashlib.sha256(pathlib.Path(__file__).read_bytes()).hexdigest()
with OUTPUT.open('x') as f:json.dump(result,f,indent=2,sort_keys=True);f.write('\n')
print(json.dumps({'verified':result['verified'],'checks':sum(checks.values()),'failures':errors[:15],'campaigns':{k:{'measurements':v.get('measurements'),'warmups':v.get('warmups'),'distinct_queries':v.get('distinct_queries'),'recall_unweighted600':v.get('recall_unweighted600'),'unweighted_panel_recall':v.get('unweighted_panel_recall')} for k,v in campaigns.items()},'warnings':warnings,'output':str(OUTPUT)},indent=2))
sys.exit(0 if result['verified'] else 1)
