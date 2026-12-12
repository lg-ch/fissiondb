"""Independent read-only audit of a delayed-publication 113M trial.

Recomputes timing and snapshot-prefix invariants from raw records. It never
launches workers, modifies native data, or promotes missing oracle evidence to
success. Completion requires an independently checked oracle and terminal unit.
"""
import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import statistics

HERE=Path(__file__).resolve().parent


def digest(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as f:
        while block:=f.read(1024*1024):h.update(block)
    return h.hexdigest()


def distribution(values):
    a=sorted(values)
    return None if not a else {'count':len(a),'median':statistics.median(a),
        'p95':a[math.ceil(.95*len(a))-1],'max':a[-1]}


def arrival(row,t0,rate):
    return t0+((row+1)*1_000_000_000+rate-1)//rate


class Audit:
    def __init__(self):self.failures=[];self.missing=[];self.proofs={};self.memories=[];self.limitations=[];self.systemd_peaks=[]
    def check(self,value,message):
        if not value:self.failures.append(message)
    def read(self,path,lines=False):
        path=Path(path)
        if not path.is_file():self.missing.append(str(path));return None
        data=path.read_bytes();self.proofs[str(path)]={'sha256':hashlib.sha256(data).hexdigest(),'bytes':len(data)}
        return [json.loads(x) for x in data.splitlines()] if lines else json.loads(data)
    def memory(self,value,origin):
        if isinstance(value,dict):
            if 'memory.max' in value and 'memory.events' in value:
                events=value['memory.events']
                if isinstance(events,str):events=dict(line.split() for line in events.splitlines())
                item={'origin':origin,**{k:int(value[k]) for k in ('memory.max','memory.peak','memory.swap.max','memory.swap.current')},
                    'rss_peak_bytes':int(value.get('rss_peak_bytes',0)),
                    'oom':{k:int(events[k]) for k in ('oom','oom_kill','oom_group_kill')}}
                self.check(4_000_000_000-4096<item['memory.max']<=4_000_000_000,origin+': shared4GBcap')
                self.check(0<item['memory.peak']<=item['memory.max'],origin+': cgrouppeak')
                self.check(item['memory.swap.max']==item['memory.swap.current']==0,origin+': swap')
                self.check(not any(item['oom'].values()),origin+': OOM')
                self.memories.append(item)
            for k,v in value.items():self.memory(v,origin+'/'+k)
        elif isinstance(value,list):
            for i,v in enumerate(value):self.memory(v,origin+'/'+str(i))


def authenticate_oracle(a,oracle,run,cfg,queries,manifests,first_responses,t0,summary):
    """Authenticate the independent numerical proof and recompute its aggregates."""
    required={'raw_queries_sha256','finaljournal_sha256','total_query_count','generations_coverage',
        'per_generation','audited_queries_path','audited_queries_sha256','journal_audit_path',
        'journal_audit_sha256','oracle_files','input_hashes','auditor_sha256','all_raw_ids_scores_validated',
        'all_snapshot_cardinalities_exact','maximum_returned_score_error','recall10_all',
        'recall10_offered_to_final_visibility','recall10_equal_query_offered_to_final_visibility'}
    a.check(required<=oracle.keys(),'oracle proof schema incomplete')
    if not required<=oracle.keys():return
    expected_gens=list(range(1,cfg['cycles']+2))
    a.check(oracle['raw_queries_sha256']==digest(run/'queries.jsonl'),'oracle raw query SHA')
    a.check(oracle['total_query_count']==len(queries) and oracle['generations_coverage']==expected_gens,'oracle query/generation coverage')
    a.check(oracle['all_raw_ids_scores_validated'] is True and oracle['all_snapshot_cardinalities_exact'] is True,'oracle raw numerical checks')
    a.check(0<=oracle['maximum_returned_score_error']<=3e-6,'oracle returned-score error')
    required_inputs={str(run/'config.json'),str(run/'batches.jsonl'),str(run/'mutations.jsonl'),cfg['truth'],cfg['cases'],cfg['normalizer_library']}
    a.check(required_inputs<=oracle['input_hashes'].keys(),'oracle input SHA coverage')
    for path,sha in oracle['input_hashes'].items():
        if not Path(path).is_file():a.missing.append(path)
        else:a.check(digest(path)==sha,'oracle input changed: '+path)
    a.check(oracle['auditor_sha256']==digest(HERE/'offline_oracle.py'),'oracle implementation changed')
    proof_rows=a.read(oracle['audited_queries_path'],True)
    journal=a.read(oracle['journal_audit_path'])
    if proof_rows is not None:a.check(digest(oracle['audited_queries_path'])==oracle['audited_queries_sha256'],'oracle query proof SHA')
    if journal is not None:
        a.check(digest(oracle['journal_audit_path'])==oracle['journal_audit_sha256'],'oracle journal proof SHA')
        a.check(journal['status']=='pass' and journal['finaljournal_sha256']==oracle['finaljournal_sha256'],'oracle journal identity')
        a.check(journal['insertions']==cfg['insertions'] and journal['records']==cfg['insertions']+6*cfg['cycles'],'oracle physical record coverage')
        a.check(journal['updates']==journal['metadata_replacements']==journal['unique_deletes']==journal['repeat_deletes']==2*cfg['cycles'],'oracle CRUD coverage')
        a.check(journal['mutation_calls']==8*cfg['cycles'] and journal['vectors_checked']==cfg['insertions']+2*cfg['cycles'],'oracle vector/mutation coverage')
        a.check(journal['journal_bytes']==manifests[expected_gens[-1]]['native']['journal_end'],'oracle final journal length')
        for flag in ('all_record_checksums','all_route_previous_chains','all_metadata_exact',
            'all_idempotency_tokens_and_payloads_exact','all_ack_boundaries_exact',
            'all_generation_prefix_hashes_exact','all_inputs_read_only','writer_excluded_by_shared_directory_and_journal_locks'):
            a.check(journal.get(flag) is True,'oracle journal check: '+flag)
    exact={}
    for path,sha in oracle['oracle_files'].items():
        value=a.read(path)
        if value is None:continue
        a.check(digest(path)==sha,'oracle generation file SHA: '+path)
        g=value['generation'];a.check(g not in exact,'duplicate exact oracle generation')
        exact[g]=value
        if g in manifests:
            native=manifests[g]['native']
            a.check(all(value[k]==native[nk] for k,nk in (('count','total_count'),('journal_end','journal_end'),('deleted','deleted'),('requests','requests'))),'oracle generation snapshot '+str(g))
    a.check(sorted(exact)==expected_gens,'exact oracle file coverage')
    if proof_rows is None:return
    a.check(len(proof_rows)==len(queries),'oracle raw query proof coverage')
    bygen=defaultdict(list);byquery=defaultdict(list);recalls=[];concurrent=[];ambiguous=0
    final_time=first_responses[expected_gens[-1]]['time_ns']
    for raw,proof in zip(queries,proof_rows):
        seq=raw['sequence'];g=raw['generation'];ordinal=raw['ordinal']
        a.check((proof['sequence'],proof['generation'],proof['ordinal'])==(seq,g,ordinal),'oracle raw query alignment '+str(seq))
        if g not in exact or str(ordinal) not in exact[g]['oracles']:
            a.check(False,'missing exact query oracle '+str(seq));continue
        o=exact[g]['oracles'][str(ordinal)]
        a.check(len(o['ids'])==len(set(o['ids']))==10,'oracle top10 '+str(seq))
        a.check(proof['oracle_ids']==o['ids'] and proof['eligible_count']==o['eligible_count'],'oracle exact query identity '+str(seq))
        a.check(raw['stats']['snapshot']['filter_cardinality']==o['eligible_count'],'oracle raw filter cardinality '+str(seq))
        recall=len(set(raw['ids'])&set(o['ids']))/10
        a.check(abs(proof['recall10']-recall)<1e-12 and proof['raw_ids_scores_validated'] is True,'oracle recall/query validation '+str(seq))
        active=t0<=raw['start_ns']<=final_time
        a.check(proof['in_offered_to_final_visibility_interval']==active,'oracle interval membership '+str(seq))
        a.check(proof['boundary_gap']==o['boundary_gap'] and proof['numeric_boundary_ambiguous']==(o['boundary_gap']<=6e-6),'oracle boundary ambiguity '+str(seq))
        ambiguous+=int(proof['numeric_boundary_ambiguous']);recalls.append(recall);bygen[g].append(recall)
        if active:concurrent.append(recall);byquery[ordinal].append(recall)
    if not recalls or not concurrent:return
    for g,values in bygen.items():
        reported=oracle['per_generation'].get(str(g),{})
        a.check(reported.get('queries')==len(values) and abs(reported.get('recall10',-1)-statistics.mean(values))<1e-12,'oracle per-generation aggregate '+str(g))
    means={'recall10_all':statistics.mean(recalls),'recall10_offered_to_final_visibility':statistics.mean(concurrent),
        'recall10_equal_query_offered_to_final_visibility':statistics.mean(statistics.mean(v) for v in byquery.values())}
    for field,value in means.items():a.check(abs(oracle[field]-value)<1e-12,'oracle aggregate '+field)
    summary.update(means)
    summary.update(exact_oracle_query_count=len(recalls),exact_oracle_per_generation={str(g):statistics.mean(v) for g,v in bygen.items()},
        numeric_boundary_ambiguous_query_count=ambiguous,maximum_returned_score_error=oracle['maximum_returned_score_error'])


def run_audit(run, *, oracle_path=None, final_unit_path=None):
    run=Path(run).resolve();a=Audit();summary={}
    cfg=a.read(run/'config.json');launch=a.read(run/'launch.json');clock=a.read(run/'clock.json')
    launched=a.read(run/'launch-result.json');reader_ready=a.read(run/'reader-ready.json')
    batches=a.read(run/'batches.jsonl',True);queries=a.read(run/'queries.jsonl',True)
    exports=a.read(run/'exports.jsonl',True);mutations=a.read(run/'mutations.jsonl',True)
    transitions=a.read(run/'reader-transitions.jsonl',True);queue=a.read(run/'backlog.jsonl',True)
    report=a.read(run/'report.json');reader=a.read(run/'reader-report.json')
    identities_before=a.read(run/'source-identities-before.json');identities_after=a.read(run/'source-identities-after.json')
    if any(v is None for v in (cfg,launch,clock,launched,reader_ready,batches,queries,exports,mutations,transitions,queue,report,reader,identities_before,identities_after)):
        return finish(a,summary,run)
    t0=clock['t0_ns'];rate=clock['rate'];target=cfg['insertions'];cycle_rows=cfg['rows_per_cycle'];cycles=cfg['cycles'];base=cfg['corpus_count']
    a.check(base==113_520_750 and cfg['dim']==1024,'113M/1024 corpus contract')
    a.check(rate==cfg['offered_rate']==1000 and clock['insertions']==target,'fixed offered rate/target')
    a.check(launched['returncode']==0 and int(launched['properties']['MainPID'])>0,'successful live parent launch')
    a.check(reader_ready['pid']>0 and reader_ready['pid']!=int(launched['properties']['MainPID']) and reader_ready['time_ns']<t0,'separate reader ready before offered clock')
    a.memory(reader_ready,'reader-ready')
    a.check(target==cycles*cycle_rows and cycles>=4 and cfg['batch_size']==256,'four cycles and batch contract')
    a.check(cfg['shared_cgroup'] and cfg['memory_max']==4_000_000_000,'one shared cgroup contract')
    a.check(cfg['protocol']['fixed_query_nprobe']==12288 and cfg['protocol']['fixed_query_rerank']==400,'frozen query parameters')
    a.check(len(identities_before)==9 and len({x['path'] for x in identities_before})==9,'immutable source identity coverage')
    a.check(identities_before==identities_after,'immutable source identities changed')
    a.check(launch['config_sha256']==digest(run/'config.json'),'config changed after launch')
    for key in ('runner_source_hashes','python_bindings','input_hashes'):
        for path,sha in launch[key].items():
            p=Path(path)
            if not p.is_file():a.missing.append(path)
            else:a.check(digest(p)==sha,'sealed input changed: '+path)
    a.check(len(batches)*256==target,'batch coverage')
    previous_ack=0;previous_journal=0;cycle_ack_lateness=[]
    for i,b in enumerate(batches):
        origin=f'batch{i}';first=i*256
        a.check(b['sequence']==i and b['source_first']==first and b['count']==256,origin+': source contiguous')
        a.check(b['ids_first']==base+first,origin+': ID contiguous')
        a.check(b['arrival_first_ns']==arrival(first,t0,rate) and b['arrival_last_ns']==arrival(first+255,t0,rate),origin+': independent clock')
        a.check(b['start_ns']>=b['arrival_last_ns'] and b['ack_ns']>=b['start_ns']>=previous_ack,origin+': timestamp order')
        a.check(abs(b['ack_ms']-(b['ack_ns']-b['start_ns'])/1e6)<1e-6,origin+': ACK duration')
        state=b['snapshot']
        a.check(state['allocated_count']==base+first+256,origin+': ACK count')
        a.check(state['journal_bytes']>previous_journal,origin+': journal monotonic')
        previous_ack=b['ack_ns'];previous_journal=state['journal_bytes']
        if (first+256)%cycle_rows==0:
            cycle_ack_lateness.append({'cycle':(first+256)//cycle_rows,'insertions':first+256,
                'ack_ns':b['ack_ns'],'scheduled_last_arrival_ns':b['arrival_last_ns'],
                'lateness_seconds':(b['ack_ns']-b['arrival_last_ns'])/1e9})
    a.check(len(cycle_ack_lateness)==cycles,'cycle ACK coverage')
    state_mut=[x for x in mutations if 'sequence' in x]
    retry_mut=[x for x in mutations if x['operation']=='idempotency_and_no_resurrection_check']
    a.check(len(state_mut)==8*cycles and [x['sequence'] for x in state_mut]==list(range(1,8*cycles+1)),'mutation ledger contiguous')
    a.check(len(retry_mut)==cycles and all(x['update_deleted_rejected'] and x['retry_id']==x['id'] for x in retry_mut),'idempotency/deleted-update checks')
    for m in state_mut:a.check(m['time_ns']<=m['start_ns']<=m['ack_ns'],'mutation intent/ACK ordering')
    manifest={};first_responses={};gens_expected=list(range(1,cycles+2));checkpoint_intervals=[]
    a.check([e['generation'] for e in exports]==gens_expected,'generation export coverage/order')
    for e in exports:
        g=e['generation'];m=a.read(e['manifest']);fr=a.read(run/f'first-response-{g:04d}.json')
        if m is None or fr is None:continue
        manifest[g]=m;first_responses[g]=fr
        a.check(digest(e['manifest'])==e['manifest_sha256'],'generation manifest SHA '+str(g))
        a.check(m['generation']==g and m['cycle']==g-1,'generation identity '+str(g))
        a.check(m['insertions']==(g-1)*cycle_rows and m['mutation_events']==(g-1)*8,'generation prefix '+str(g))
        a.check(e['insertions']==m['insertions'] and e['mutation_events']==m['mutation_events'],'export command prefix '+str(g))
        n=m['native'];ws=m['writer_stats']
        a.check(n['rc']==0 and n['generation']==g and n['total_count']==base+m['insertions'],'native export identity '+str(g))
        a.check(n['journal_end']==ws['journal_bytes'] and n['deleted']==ws['deleted_count'],'native exported snapshot '+str(g))
        a.check(ws['fission']['pending_cells']==ws['fission']['preparing']==0,'export not drained '+str(g))
        a.check(n['journal_prefix_reused']+n['journal_bytes_copied']==n['journal_end'],'journal transfer accounting '+str(g))
        a.check(n['code_source_bytes_read']==n['code_bytes'] and n['code_bytes_written']<=n['code_bytes'],'code transfer accounting '+str(g))
        a.check(n['writer_lock_held_ns']<=n['total_ns']<=n['call_end_ns']-n['call_start_ns'],'native export timing '+str(g))
        a.check(m['drain_started_ns']<=m['drain_ended_ns']<=n['call_start_ns']<=n['call_end_ns']<=m['completed_ns'],'export boundary order '+str(g))
        a.check(fr['generation']==g and fr['manifest_sha256']==e['manifest_sha256'],'first response identity '+str(g))
        a.check(fr['visible_insertions']==m['insertions'] and fr['visible_mutation_events']==m['mutation_events'],'first response prefix '+str(g))
        a.memory(m,'generation'+str(g))
        if cfg.get('writer_checkpoint_each_publication'):
            a.check(cfg.get('runner_entrypoint')=='run_v2.py','v2 runner entrypoint')
            reference=m.get('writer_checkpoint')
            a.check(isinstance(reference,dict),'missing writer checkpoint reference '+str(g))
            if not isinstance(reference,dict):continue
            a.check(e.get('writer_checkpoint')==reference,'export/checkpoint reference mismatch '+str(g))
            cp=a.read(reference['path'])
            if cp is None:continue
            a.check(digest(reference['path'])==reference['sha256'],'writer checkpoint receipt SHA '+str(g))
            a.check(cp['generation']==g and cp['cycle']==g-1,'writer checkpoint generation '+str(g))
            a.check(m['drain_ended_ns']<=cp['started_ns']<=cp['ended_ns']<=n['call_start_ns'],'checkpoint/export timestamp order '+str(g))
            a.check(cp['included_in_offered_clock']==(g>1) and (cp['started_ns']>=t0 if g>1 else cp['ended_ns']<t0),'checkpoint included in fixed clock '+str(g))
            wall=(cp['ended_ns']-cp['started_ns'])/1e9
            a.check(abs(cp['wall_seconds']-wall)<1e-12 and reference['wall_seconds']==cp['wall_seconds'],'checkpoint wall accounting '+str(g))
            before_cp=cp['before'];after_cp=cp['after']
            for name in ('allocated_count','active_count','deleted_count','journal_bytes','idempotency_records'):
                a.check(before_cp[name]==after_cp[name]==ws[name],'checkpoint logical mutation '+str(g)+'/'+name)
            for name in ('cells','splits','rewritten','records','largest_cell','arena_bytes','max_cells','pending_cells','preparing'):
                a.check(before_cp['fission'][name]==after_cp['fission'][name]==ws['fission'][name],'checkpoint topology mutation '+str(g)+'/'+name)
            for name in ('live.log','fission.codes'):
                for field in ('device','inode','bytes'):
                    a.check(cp['inputs'][name][field]==cp['outputs'][name][field],'checkpoint changed source identity '+str(g)+'/'+name+'/'+field)
            h=cp['header'];a.check(len(h)==16,'checkpoint header length '+str(g))
            if len(h)==16:
                a.check(h[0]==0x314e4f4953534946 and h[1]==2 and h[5]==n['journal_end'],'checkpoint header/end '+str(g))
                a.check(h[3:5]==[cp['outputs']['live.log'][k] for k in ('device','inode')] and h[6:8]==[cp['outputs']['fission.codes'][k] for k in ('device','inode')],'checkpoint source bindings '+str(g))
                a.check(h[8]==cfg['dim'] and h[11]==ws['fission']['cells'] and h[13]==ws['fission']['splits'] and h[14]==ws['fission']['rewritten'] and h[15]==ws['fission']['records'],'checkpoint topology header '+str(g))
            a.check(len(cp['source_state_sha256'])==64 and all(c in '0123456789abcdef' for c in cp['source_state_sha256']),'checkpoint source state SHA syntax '+str(g))
            checkpoint_intervals.append({'generation':g,'seconds':wall,'inside_offered_clock':g>1})
            a.memory(cp,'writer-checkpoint'+str(g))
    if cfg.get('writer_checkpoint_each_publication'):
        a.check(len(checkpoint_intervals)==cycles+1,'writer checkpoint receipt coverage')
        summary['writer_checkpoint_intervals']=checkpoint_intervals
        summary['writer_checkpoint_seconds_inside_offered_clock']=sum(x['seconds'] for x in checkpoint_intervals if x['inside_offered_clock'])
    loaded={x['generation']:x for x in transitions if x['event']=='loaded'}
    activated={x['generation']:x for x in transitions if x['event']=='activated'}
    a.check(sorted(loaded)==gens_expected and sorted(activated)==gens_expected,'reader transition coverage')
    for g,m in manifest.items():
        if g not in loaded or g not in activated:continue
        load=loaded[g];act=activated[g];native=load['native'];expected=m['native']
        a.check(native['readonly']==1 and native['prepared_loads']==1,'strict prepared load '+str(g))
        a.check(native['fission_replay_records']==native['fission_rebuild_calls']==0,'reader performed Fission rebuild/replay '+str(g))
        for k in ('generation','total_count','journal_end','deleted','requests'):
            a.check(native[k]==expected[k],'loaded generation mismatch '+str(g)+'/'+k)
        a.check(load['time_ns']<=act['time_ns']<=first_responses[g]['query_start_ns']<=first_responses[g]['time_ns'],'publication/open/first response order '+str(g))
        a.check(load['live_rows_bytes_after_open']==m['insertions']*cfg['dim']*4,'derived row allocation '+str(g))
        if g>1:
            a.check(act['old_generation']==g-1 and act['old_bank_closed_ns']>=act['time_ns'],'old bank close '+str(g))
        if g>2 and (g-1) in activated:
            a.check(activated[g-1]['old_bank_closed_ns']<=expected['call_start_ns'],'bank reused before close '+str(g))
    cases=a.read(cfg['cases']);truth_validation=None
    # Cases source exposes the same fixed80-case panel as prior native oracle.
    if cases is not None:
        selected=cases['cases'][0]['queries']
        # Split labels are authenticated through the exact native-truth NPZ.
        import numpy as np
        with np.load(cfg['truth'],allow_pickle=False) as t:
            truth_validation=set(map(int,np.flatnonzero(t['splits']=='validation')))
            a.check(len(truth_validation)==64,'fixed64validation panel')
            a.check([x['query_id'] for x in selected]==list(t['query_ids']),'truth/cases ID alignment')
    seen=defaultdict(set);query_count=Counter();last_end=None;gaps=[]
    for seq,q in enumerate(queries):
        g=q['generation'];m=manifest.get(g)
        a.check(q['sequence']==seq and q['start_ns']<=q['end_ns'],'query sequence/time '+str(seq))
        if last_end is not None:
            a.check(q['start_ns']>=last_end,'concurrent primary query calls '+str(seq))
            gap=(q['end_ns']-last_end)/1e6;gaps.append(gap)
            a.check(abs(q['response_gap_ms']-gap)<1e-6,'responsegap '+str(seq))
        last_end=q['end_ns']
        a.check(0<=q['total_ms']<=(q['end_ns']-q['start_ns'])/1e6+.01,'query walltime mismatch '+str(seq))
        if m:
            a.check(q['manifest_sha256']==digest(Path(run/'generations'/f'g{g:04d}.json')),'query manifest mismatch '+str(seq))
            snap=q['stats']['snapshot'];native=m['native']
            a.check(snap['count']==native['total_count'] and snap['journal_bytes']==native['journal_end'] and snap['deleted_count']==native['deleted'],'mixed query snapshot '+str(seq))
            if g in activated:a.check(q['generation_activation_ns']==activated[g]['time_ns']<=q['start_ns'],'query activated snapshot '+str(seq))
        a.check(len(q['ids'])==len(set(q['ids']))==len(q['scores'])==10,'query top10 '+str(seq))
        a.check(all(math.isfinite(x) for x in q['scores']) and all(x>=y for x,y in zip(q['scores'],q['scores'][1:])),'query score order '+str(seq))
        seen[g].add(q['ordinal']);query_count[g]+=1
    if truth_validation is not None:
        for g in gens_expected:a.check(seen[g]==truth_validation,'generation panel incomplete '+str(g))
    for g,fr in first_responses.items():
        matched=[q for q in queries if q['generation']==g]
        if matched:
            q=matched[0]
            a.check(q['sequence']==fr['sequence'] and q['start_ns']==fr['query_start_ns'] and q['end_ns']==fr['time_ns'],'first response raw match '+str(g))
    lag_arrival=[];lag_ack=[];lag_mutation=[];cycle_visibility=[]
    for b in batches:
        candidates=[(g,m) for g,m in manifest.items() if m['insertions']>=b['source_first']+b['count']]
        if not candidates:continue
        g,m=min(candidates);visible=first_responses[g]['time_ns']
        a.check(visible>=b['ack_ns'],'visible before durable ACK '+str(b['sequence']))
        lag_ack.extend([(visible-b['ack_ns'])/1e9]*b['count'])
        lag_arrival.extend((visible-arrival(i,t0,rate))/1e9 for i in range(b['source_first'],b['source_first']+b['count']))
    for mutation in state_mut:
        candidates=[(g,m) for g,m in manifest.items() if m['mutation_events']>=mutation['sequence']]
        if not candidates:continue
        g,_=min(candidates);visible=first_responses[g]['time_ns']
        a.check(visible>=mutation['ack_ns'],'mutation visible before ACK '+str(mutation['sequence']))
        lag_mutation.append((visible-mutation['ack_ns'])/1e9)
    for g in range(2,cycles+2):
        if g not in first_responses or g-1 not in first_responses:continue
        fr=first_responses[g];before_fr=first_responses[g-1]
        elapsed=(fr['time_ns']-before_fr['time_ns'])/1e9
        cycle_visibility.append({'generation':g,'first_response_ns':fr['time_ns'],'newly_visible':cycle_rows,
            'seconds_since_previous_first_response':elapsed,'visible_vectors_per_second_between_publications':cycle_rows/elapsed})
    for sample in queue:
        due=min(target,max(0,(sample['time_ns']-t0)*rate//1_000_000_000));ack=sample['acknowledged'];visible=sample['visible']
        a.check(sample['offered']==due and 0<=visible<=ack<=due,'backlog prefix/order')
        a.check(sample['not_acknowledged']==due-ack and sample['not_visible']==due-visible,'backlog count')
        ages={'oldest_unacknowledged_age_seconds':(sample['time_ns']-arrival(ack,t0,rate))/1e9 if due>ack else 0,
              'oldest_not_visible_age_seconds':(sample['time_ns']-arrival(visible,t0,rate))/1e9 if due>visible else 0}
        for name,value in ages.items():a.check(abs(sample[name]-value)<1e-9,'backlog age '+name)
    final=first_responses.get(cycles+1)
    if final:
        duration=(final['time_ns']-t0)/1e9
        active=[q for q in queries if t0<=q['start_ns']<=final['time_ns']]
        latency=distribution([q['total_ms'] for q in active])
        a.check(report['final_first_response_ns']==final['time_ns'] and report['clock_t0_ns']==t0,'reported clock')
        a.check(abs(report['vectors_per_second_including_final_publication_drain']-target/duration)<1e-9,'reported visible throughput')
        a.check(report['query_latency_in_offered_to_final_visibility_interval']['p95_ms']==latency['p95'],'reported latency p95')
        summary.update({'offered_vectors_per_second':rate,'offered_insertions':target,'acknowledged_insertions':len(batches)*256,
            'published_insertions':final['visible_insertions'],'elapsed_to_final_first_response_seconds':duration,
            'vectors_per_second_including_final_publication_drain':target/duration,'served_query_latency_ms':latency,
            'outer_query_call_envelope_ms':distribution([(q['end_ns']-q['start_ns'])/1e6 for q in active]),
            'query_calls':len(queries),'query_calls_during_offered_to_final_visible':len(active),
            'per_generation_query_calls':dict(query_count),'inter_response_gap_ms':distribution(gaps),
            'first_visibility_from_arrival_seconds':distribution(lag_arrival),'first_visibility_from_ack_seconds':distribution(lag_ack),
            'mutation_first_visibility_from_ack_seconds':distribution(lag_mutation),
            'per_cycle_ack_lateness':cycle_ack_lateness,'per_cycle_visible_throughput':cycle_visibility,
            'freshness_at_most900s':bool(lag_arrival) and max(lag_arrival)<=900 and len(lag_mutation)==len(state_mut) and max(lag_mutation,default=0)<=900,
            'cycle_ack_catchup_within2s':bool(cycle_ack_lateness) and max(x['lateness_seconds'] for x in cycle_ack_lateness)<=2,
            'p95_strict_under400ms':latency['p95']<400,
            'interpretation':'Paced input and finite publication trial; no peak>1000/s, long-term bounded backlog, network replica or1B claim.'})
    for name,value in [('report',report),('reader-report',reader),('reader-transitions',transitions)]:a.memory(value,name)
    observed_membership=False
    expected_pids={int(launched['properties']['MainPID']),reader_ready['pid']}
    for path in sorted((run/'observations').glob('*.json')):
        observation=a.read(path)
        if observation is None:continue
        if observation.get('capture_invalid_reason') or observation.get('properties',{}).get('ControlGroup',None)=='':
            a.limitations.append('Excluded unavailable/invalid cgroup observation: '+str(path));continue
        pids=set(observation.get('cgroup_pids',[]))
        a.check(pids<=expected_pids,'unexpected process in measured cgroup: '+str(path))
        observed_membership|=pids==expected_pids
        a.check(observation['properties']['InvocationID']==launched['properties']['InvocationID'],'observation invocation changed')
        for category,items in observation.get('source_integrity',{}).items():
            a.check(all(items.values()),'observed source integrity failure: '+category)
        a.memory(observation,'observation/'+path.name)
    a.check(observed_membership,'missing runtime evidence of writer and reader in same cgroup')
    summary['shared_cgroup_process_ids']=sorted(expected_pids)
    if oracle_path is None:oracle_path=run/'oracle-audit.json'
    oracle=a.read(oracle_path)
    if oracle is not None:
        a.check(oracle.get('status')=='pass','exact per-generation oracle failed')
        summary['oracle_evidence']=str(oracle_path)
        authenticate_oracle(a,oracle,run,cfg,queries,manifest,first_responses,t0,summary)
    if final_unit_path is None:final_unit_path=run/'final-unit.json'
    final_unit=a.read(final_unit_path)
    if final_unit is not None:
        captures_before=len(a.memories)
        # A stale progress snapshot nested in final-unit is not post-close evidence.
        a.memory(final_unit.get('memory',{}),'final-unit/memory')
        terminal_counters=len(a.memories)>captures_before
        p=final_unit.get('properties',final_unit)
        a.check(p['InvocationID']==launched['properties']['InvocationID'] and bool(p['InvocationID']),'unit invocation changed')
        a.check(p['MainPID']=='0' and p['SubState']!='running' and p['Result']=='success' and p['ExecMainStatus']=='0','unit terminal success')
        a.check(4_000_000_000-4096<int(p['MemoryMax'])<=4_000_000_000 and p['MemorySwapMax']=='0','terminal unit limit')
        if 'MemoryPeak' in p:
            peak=int(p['MemoryPeak']);a.check(0<peak<=int(p['MemoryMax']),'terminal systemd memory peak')
            a.check(peak>=max((v['memory.peak'] for v in a.memories),default=0),'terminal systemd peak below earlier observation')
            a.systemd_peaks.append(peak)
        a.check(terminal_counters or bool(a.systemd_peaks),'missing full-unit memory peak evidence')
        summary['terminal_memory_events_available']=terminal_counters
        if not terminal_counters:
            a.limitations.append('Systemd retained the full-unit MemoryPeak but removed the terminal cgroup; terminal memory.events and swap.current are unavailable. Earlier captured counters are reported without inventing post-exit values.')
        if cfg.get('writer_checkpoint_each_publication'):
            closed=a.read(run/'terminal-memory.json')
            if closed is not None:
                before_close_capture=len(a.memories);a.memory(closed.get('memory',{}),'terminal-memory/memory')
                a.check(len(a.memories)>before_close_capture,'missing v2 post-close memory counters')
                a.check(closed.get('writer_closed') is True and closed.get('reader_exited') is True and closed.get('sources_closed') is True,'v2 post-close cleanup completion')
                a.check(closed['time_ns']>=report['final_first_response_ns'],'v2 post-close timestamp')
                summary['post_close_memory_events_available']=len(a.memories)>before_close_capture
    return finish(a,summary,run)


def finish(a,summary,run):
    summary['memory_peak_all_captured_phases_bytes']=max([x['memory.peak'] for x in a.memories]+a.systemd_peaks,default=None)
    summary['rss_peak_any_process_bytes']=max((x['rss_peak_bytes'] for x in a.memories),default=None)
    return {'utc':datetime.now(timezone.utc).isoformat(),'status':'fail' if a.failures else ('incomplete' if a.missing else 'pass'),
        'scope':'Independent timing, source, prepared-generation and snapshot audit; exact numerical oracle is required as separately authenticated evidence.',
        'run':str(run),'failures':a.failures,'missing':a.missing,'limitations':a.limitations,'summary':summary,
        'memory_captures':a.memories,'proofs':a.proofs,'auditor_sha256':digest(__file__)}


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('run',type=Path);p.add_argument('--oracle',type=Path);p.add_argument('--final-unit',type=Path)
    p.add_argument('--output',type=Path);args=p.parse_args()
    result=run_audit(args.run,oracle_path=args.oracle,final_unit_path=args.final_unit)
    encoded=json.dumps(result,indent=2,allow_nan=False)+'\n'
    if args.output:
        with args.output.open('x') as out:out.write(encoded)
    print(json.dumps({k:result[k] for k in ('status','failures','missing','summary')},indent=2))
    raise SystemExit(0 if result['status']=='pass' else 1)
