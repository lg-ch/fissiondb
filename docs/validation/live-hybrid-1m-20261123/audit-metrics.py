#!/usr/bin/env python3
"""Post-campaign metric audit; native agent audits IDs/payload/masks/reopen.

Read-only, no benchmarks/GT generation. Requires a finished campaign. Output
is exclusive outside the campaign. Historical pilot raw-dot GT is diagnostic.
"""
import hashlib,json,math,statistics,sys
from pathlib import Path


def read(path):return json.loads(path.read_text())
def rows(path):return [json.loads(line) for line in path.read_text().splitlines() if line]
def digest(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as f:
        for data in iter(lambda:f.read(1024**2),b''):h.update(data)
    return h.hexdigest()


def distribution(values):
    v=sorted(values)
    def p(f):
        if not v:return None
        at=(len(v)-1)*f;lo=int(at);hi=min(lo+1,len(v)-1)
        return v[lo]+(v[hi]-v[lo])*(at-lo)
    return dict(count=len(v),mean=statistics.mean(v) if v else None,p50=statistics.median(v) if v else None,p95=p(.95),p99=p(.99),maximum=v[-1] if v else None)


def resource_ok(s):
    events=dict(line.split() for line in s['memory.events'].splitlines())
    return (990000000<=int(s['memory.max'])<=1000000000 and int(s['memory.peak'])<=int(s['memory.max'])
        and s['memory.swap.max']=='0' and not int(events['oom']) and not int(events['oom_kill']))


def report_resources(value):
    if isinstance(value,dict):
        if {'rss_bytes','maxrss_bytes','memory.max','memory.events'}<=set(value):return [value]
        return [resource for child in value.values() for resource in report_resources(child)]
    if isinstance(value,list):return [resource for child in value for resource in report_resources(child)]
    return []


def audit(root,supplement=None):
    plan=read(root/'plan.json');progress=read(root/'progress.json');failures=[]
    def check(test,message):
        if not test:failures.append(message)
    final_root=root;effective_plan=plan
    if progress['state']!='complete_verified':
        if supplement is None:raise RuntimeError('Campaign must finish; incomplete runs are not audited as successes')
        final_root=Path(supplement).resolve();effective_plan=read(final_root/'plan.json');proof=read(final_root/'supplement.json')
        check(progress['state']=='failed' and progress['completed']==['baseline','live','oracle'],'Unexpected original incomplete campaign state')
        changed=sorted(k for k in set(plan)|set(effective_plan) if plan.get(k)!=effective_plan.get(k))
        check(changed==['oracle_score_absolute_tolerance','output'],'Supplement changes more than output and precision check')
        check(proof['original_plan_sha256']==digest(root/'plan.json'),'Supplement original plan provenance differs')
        check(proof['original_failure_sha256']==digest(root/'failure-final.json'),'Original failure was changed')
        check(read(final_root/'final.json')['verified'] is True,'Final supplement not verified')
        for name,record in proof['input_copies'].items():
            check(digest(final_root/name)==record['sha256']==digest(root/name),'Supplement input differs: '+name)
    ops=rows(root/'operations.jsonl');queries=rows(root/'queries.jsonl');samples=rows(root/'samples.jsonl');live=read(root/'live.json')
    expected=sum(s[2] for s in plan['stream_segments'])+plan['tail_operations']
    check(len(ops)==expected,'Operation count differs from plan')
    check([r['receipt']['sequence'] for r in ops]==list(range(1,expected+1)),'Receipts have gaps or duplicate sequences')
    check(all(a['ack_monotonic']<=b['ack_monotonic'] for a,b in zip(ops,ops[1:])),'ACK clock is not monotonic')
    check(all(a['at_monotonic']<=b['at_monotonic'] for a,b in zip(samples,samples[1:])),'Observation clock not monotonic')
    for field in ('accepted_seq','visible_seq'):
        check(all(a['state'][field]<=b['state'][field] for a,b in zip(samples,samples[1:])),field+' regressed')
    check(all(s['state']['pending']==s['state']['accepted_seq']-s['state']['visible_seq'] for s in samples),'Pending queue inconsistent with sequence watermarks')
    check(samples[-1]['state']['visible_seq']==samples[-1]['state']['accepted_seq']==expected,'Final mutation not visible')
    freshness=[]
    for op in ops:
        observed=next((s for s in samples if s['state']['visible_seq']>=op['receipt']['sequence']),None)
        check(observed is not None,'ACK has no observed visibility')
        if observed:freshness.append(max(0,observed['at_monotonic']-op['ack_monotonic']))
    # Detection timestamps are captured AFTER stats() in the frozen runner.
    source=Path(plan['source_root'])/'experiments/lexical_cascade/bench_live_hybrid.py'
    code=source.read_text()
    check("observed=live.stats()\n                row=dict(at_monotonic=time.monotonic()" in code,'Visibility clock starts before observing state')
    check("observed=live.stats()\n            last=dict(at_monotonic=time.monotonic()" in code,'Last visibility clock starts before observing state')
    check(digest(source)==plan['frozen_sha256'][str(source)],'Timing source differs from frozen plan')
    check(len(queries)==live['queries'],'Query count/report differs')
    for q in queries:
        check(q['started_monotonic']<=q['finished_monotonic'],'Invalid query timestamps')
        check(q['stats']['total_ms']<=q['ms']+.1,'Public API timing exceeds timed call')
    cases=('unfiltered','cat1','date1','date01','cat_and_date','canary')
    phases=('main','drain-main','tail','drain-tail')
    latency={phase:{case:distribution(q['ms'] for q in queries if q['case']==case and q['ingestion_phase']==phase) for case in cases} for phase in phases}
    for phase in phases:
        for case in cases:
            check(latency[phase][case]==live['latency_by_ingestion_phase'][phase][case],'Latency aggregate differs from every raw query: '+phase+'/'+case)
    states=[q['resources'] for q in queries]+[s['resources'] for s in samples]
    stage_resources={}
    for stage in plan['stages']:
        stage_root=final_root if stage=='final' else root
        start=read(stage_root/(stage+'-start.json'));end=read(stage_root/(stage+'-finish.json'))
        states.extend((start['resources'],end['resources']))
        extra_files={'baseline':('baseline-old.jsonl','baseline-candidate.jsonl'),'live':('empty-overlay.jsonl',),
                     'oracle':(),'final':('final-0.jsonl','final-1.jsonl')}[stage]
        extra=[row['resources'] for name in extra_files for row in rows(stage_root/name)]
        extra += report_resources(read(stage_root/(stage+'.json')))
        if stage=='live':extra += [q['resources'] for q in queries]+[s['resources'] for s in samples]
        states.extend(extra)
        stage_rss=max(max(resource['rss_bytes'],resource['maxrss_bytes']) for resource in [start['resources'],end['resources'],*extra])
        stage_resources[stage]=dict(peak_cgroup_bytes=int(end['resources']['memory.peak']),peak_rss_bytes=stage_rss,
            initial_eviction_seconds=start['initial_eviction_seconds'],end_cgroup_stat=end['resources']['cgroup_memory_stat'],
            process_io_delta={k:end['io'][k]-start['io'][k] for k in start['io']},
            memory_events={k:int(v) for k,v in (line.split() for line in end['resources']['memory.events'].splitlines())})
    check(all(resource_ok(s) for s in states),'Memory/OOM/swap limit failure')
    oracle=read(root/'oracle.json');final=rows(final_root/'final-0.jsonl');refs={(r['case'],r['query_id']):r for r in rows(root/'oracle.jsonl')}
    aligned=plan.get('oracle_metric')=='cosine-normalized-stored-f16'
    if aligned:check(oracle.get('metric')==plan['oracle_metric'],'Oracle metric differs from declared plan')
    errors=[];quality={};head_composition={};modified={o['doc_id'] for o in ops}
    for r in final:
        truth=refs[r['case'],r['query_id']]
        recall=len(set(r['ids'])&set(truth['ids']))/len(truth['ids']) if truth['ids'] else float(not r['ids'])
        check(recall==r['rrf_recall_at_10'],'Final recall aggregate differs from final GT IDs')
        quality.setdefault(r['case'],[]).append(recall)
        composition=head_composition.setdefault(r['case'],dict(queries=0,reference_slots=0,modified_or_new_slots=0,new_slots=0,unchanged_slots=0,unchanged_hits=0,queries_with_unchanged_target=0))
        untouched=[doc for doc in truth['ids'] if doc not in modified]
        composition['queries']+=1;composition['reference_slots']+=len(truth['ids'])
        composition['modified_or_new_slots']+=sum(doc in modified for doc in truth['ids'])
        composition['new_slots']+=sum(doc>=1000000 for doc in truth['ids'])
        composition['unchanged_slots']+=len(untouched);composition['unchanged_hits']+=len(set(r['ids'])&set(untouched))
        composition['queries_with_unchanged_target']+=bool(untouched)
        scores=dict(zip(truth['dense_ids'],truth['dense_scores']))
        errors.extend(abs(float(score)-scores[doc]) for doc,score in zip(r['stats']['dense_ids'],r['stats']['dense_scores']) if doc in scores)
    if aligned:check(max(errors,default=0)<=effective_plan['oracle_score_absolute_tolerance'],'Native/independent cosine scores exceed declared tolerance')
    head=next((s for s in samples if s['state']['visible_seq']),None)
    timer=dict(first_published_sequence=head['state']['visible_seq'] if head else None,
        first_ack_to_first_publication_upper_bound_seconds=head['at_monotonic']-ops[0]['ack_monotonic'] if head else None,
        first_batch_less_than256=bool(head and head['state']['visible_seq']<256))
    tail=plan['tail_operations']
    if tail:
        timer.update(tail_operations=tail,tail_first_ack_to_visible_upper_bound_seconds=freshness[-tail],
                     tail_last_ack_to_visible_upper_bound_seconds=freshness[-1])
    for record in head_composition.values():
        record['modified_or_new_share']=record['modified_or_new_slots']/record['reference_slots'] if record['reference_slots'] else None
        record['unchanged_target_recall']=record['unchanged_hits']/record['unchanged_slots'] if record['unchanged_slots'] else None
    arrivals=[];offset=0
    for duration,rate,count in plan['stream_segments']:
        selected=ops[offset:offset+count];offset+=count
        ack_span=selected[-1]['ack_monotonic']-selected[0]['ack_monotonic']
        begin=selected[0]['ack_monotonic']-selected[0]['submit_ms']/1000
        end=selected[-1]['ack_monotonic']
        segment_queries=[q for q in queries if begin<=q['started_monotonic']<=end]
        arrivals.append(dict(operations=count,configured_ceiling_ops_per_second=rate,planned_seconds=duration,
            first_submit_to_last_ack_seconds=end-begin,ack_spacing_actual_ops_per_second=(count-1)/ack_span if ack_span else None,
            query_latency_ms={case:distribution(q['ms'] for q in segment_queries if q['case']==case) for case in cases}))
    prep_events=dict(line.split() for line in live['after_prepare_resources']['memory.events'].splitlines())
    end_events=dict(line.split() for line in live['peak_resources']['memory.events'].splitlines())
    source_note='Aligned independent cosine GT' if aligned else 'Historical pilot GT uses raw stored-f16 dot: quality is diagnostic and is NOT aligned with native rerank cosine.'
    return dict(protocol_verified=not failures,failures=failures,quality_metric_aligned=aligned,quality_note=source_note,
        runtime=str(root),plan_sha256=digest(root/'plan.json'),original_campaign_state=progress['state'],
        final_supplement=str(final_root) if final_root!=root else None,final_plan_sha256=digest(final_root/'plan.json'),operations=len(ops),queries=len(queries),
        duration_seconds=live['duration_seconds'],planned_arrival_seconds=sum(s[0] for s in plan['stream_segments']),
        submission_interval_seconds=ops[-1]['ack_monotonic']-ops[0]['ack_monotonic'],arrival_segments=arrivals,
        live_memory_limit_events_before_queries=int(prep_events['max']),
        live_memory_limit_events_after_prepare=int(end_events['max'])-int(prep_events['max']),submit_ms=distribution(o['submit_ms'] for o in ops),
        ack_to_visible_upper_bound_seconds=distribution(freshness),freshness_over60s=sum(x>60 for x in freshness),
        freshness_over300s=sum(x>300 for x in freshness),timer_evidence=timer,maximum_pending=max(s['state']['pending'] for s in samples),
        latency_by_ingestion_phase=latency,
        components_during_main_ms={case:{name:distribution(q['stats'][group][field] if group else q['stats'][field] for q in queries if q['case']==case and q['ingestion_phase']=='main')
            for name,group,field in (('lexical','text','text_ms'),('native','vector','total_ms'),('delta_wall',None,'delta_ms'))} for case in cases},
        preparation=dict(open_seconds=live['open_seconds'],prepare_base_seconds=live['prepare_base_seconds'],prepare_base_io=live['prepare_base_io']),
        final_rrf_recall_at_10={case:distribution(v) for case,v in quality.items()},
        native_oracle_common_dense_score_absolute_error=distribution(errors),final_exact_rrf_head_composition=head_composition,resources_by_stage=stage_resources,
        peak_cgroup_bytes=max(int(s['memory.peak']) for s in states),peak_rss_bytes=max(max(s['rss_bytes'],s['maxrss_bytes']) for s in states),
        empty_overlay_guard_note='Static control usesCPU17; the16empty-live checks run on the main threadCPU19. The3x guard only detects gross regressions and is not evidence of a fine latency gain. Concurrent and final search useCPU17.',
        note='All first/cold queries and maxima kept. Ingestion and drain are separated by query start phase. IO during concurrent queries is process-wide, not per-request. Separate native audit owns masks/payloads/reopen/exact baseline and process-concurrency attribution.')

if __name__=='__main__':
    result=audit(Path(sys.argv[1]).resolve(),Path(sys.argv[3]).resolve() if len(sys.argv)>3 else None)
    with Path(sys.argv[2]).open('x') as stream:json.dump(result,stream,indent=2,allow_nan=False);stream.write('\n')
    print(json.dumps(dict(protocol_verified=result['protocol_verified'],quality_metric_aligned=result['quality_metric_aligned'],failures=result['failures'])))
    sys.exit(0 if result['protocol_verified'] else 1)
