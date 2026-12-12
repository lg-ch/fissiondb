"""Bounded 113M permanent writer + prepared-generation search replica trial.

Input arrivals follow one immutable clock. The source-backed pending queue is
reported explicitly; native durable ACK and reader visibility remain separate.
"""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import time
import traceback

import numpy as np
from fissiondb import AnchorIndex
from generation import export as export_generation
from measure import CONFIG,WORK,Sources,distribution,limits,open_index,workload
from protocol_helpers import append,arrival_ns,backlog,offered_count,publish,sha,sync_directory,wait_until
from routing import stats as route_stats

HERE=Path(__file__).resolve().parent


def identity(path):
    p=Path(path);s=p.stat()
    return {'path':str(p),'device':s.st_dev,'inode':s.st_ino,'bytes':s.st_size,
        'mtime_ns':s.st_mtime_ns,'ctime_ns':s.st_ctime_ns}


def source_paths():
    return [Path(CONFIG['base']),Path(CONFIG['metadata_source'])]+[
        Path(CONFIG['index'])/name for name in ('meta.txt','anchors.bin','offs.bin','scale.bin','blocks.bin')]+[
        Path(CONFIG['residual'])/name for name in ('residual.meta','res512.bin')]


def plain_open():
    return AnchorIndex(CONFIG['index'],CONFIG['base'],residual_dir=CONFIG['residual'],
        live_dir=CONFIG['live'],ordered_fields=CONFIG['ordered_fields'],
        fission_cell_capacity=CONFIG['cell_capacity'],fission_max_cells=CONFIG['max_cells'],auto_pack_bytes=0)


def initialize():
    started=time.monotonic_ns();limits()
    live=Path(CONFIG['live']);assert not live.exists(), 'Refuse to replace an existing writer overlay'
    live.parent.mkdir(parents=True,exist_ok=True)
    assert shutil.disk_usage(live.parent).free>=CONFIG['min_free_disk_bytes']+20_000_000_000
    with plain_open() as index:
        assert index.count==CONFIG['corpus_count'] and not index.deleted_count
        assert index.stats()['journal_bytes']==64
    src=Path(CONFIG['metadata_source']);dst=live/'base-tags.bin'
    with src.open('rb') as source,dst.open('xb') as target:
        while block:=source.read(1024*1024):target.write(block)
        target.flush();os.fsync(target.fileno())
    sync_directory(live)
    assert sha(dst)==CONFIG['metadata_sha256']
    assert (src.stat().st_dev,src.stat().st_ino)!=(dst.stat().st_dev,dst.stat().st_ino)
    publish(WORK/'initialization.json',{'status':'complete','started_ns':started,
        'ended_ns':time.monotonic_ns(),'private_metadata_bytes':dst.stat().st_size,
        'private_metadata_sha256':sha(dst),'copy_method':'bounded1MiB private copy',
        'memory':limits()})


def bank_files(bank):
    result={}
    for p in sorted(bank.iterdir()):
        if p.is_file():
            info=identity(p)
            if p.stat().st_size<=32*1024*1024 and p.name!='live.log':info['sha256']=sha(p)
            result[p.name]=info
    return result


def copy_schema(bank):
    source=Path(CONFIG['live'])/'ordered-fields.json';target=bank/source.name
    if target.exists():assert target.read_bytes()==source.read_bytes()
    else:
        with target.open('xb') as out:
            out.write(source.read_bytes());out.flush();os.fsync(out.fileno())
        sync_directory(bank)


def current_visible():
    p=WORK/'visible.json'
    return json.loads(p.read_text())['visible_insertions'] if p.exists() else 0


def main():
    assert CONFIG.get('writer_checkpoint_each_publication') is True
    assert CONFIG.get('runner_entrypoint')=='run_v2.py'
    assert CONFIG['insertions']==CONFIG['cycles']*CONFIG['rows_per_cycle']
    assert CONFIG['rows_per_cycle']%256==0 and CONFIG['batch_size']==256
    assert CONFIG['offered_rate']==1000 and CONFIG['memory_max']==4_000_000_000
    assert CONFIG['cycles']>=4
    before=[identity(p) for p in source_paths()]
    publish(WORK/'source-identities-before.json',before)
    initialize();sources=Sources();truth,cases=workload()
    validation=list(map(int,np.flatnonzero(truth['splits']=='validation')))
    changed={};mutation_count=0;receipts=[];exports=[];reader=None;index=None;t0=None
    acked=0;last_ack_ns=None;max_backlog_age=0.0;cycle_ack_lateness=[]
    generation_dir=WORK/'generations';generation_dir.mkdir()
    bank_root=WORK/'data/banks';bank_root.mkdir()
    for number in range(2):(bank_root/f'bank{number}').mkdir()
    log=WORK/'reader.log'
    child_log=log.open('xb')
    with (WORK/'batches.jsonl').open('x') as batches,(WORK/'mutations.jsonl').open('x') as mutations,\
         (WORK/'intents.jsonl').open('x') as intents,(WORK/'exports.jsonl').open('x') as export_log,\
         (WORK/'backlog.jsonl').open('x') as queue_log:
        def check_reader():
            if reader is not None and reader.poll() is not None:
                raise RuntimeError(f'Reader exited unexpectedly: {reader.returncode}')
            if (WORK/'reader-failed.json').exists():
                raise RuntimeError('Reader failure: '+(WORK/'reader-failed.json').read_text())
        def sample(label):
            nonlocal max_backlog_age
            if t0 is None:return
            row=backlog(time.monotonic_ns(),t0,CONFIG['offered_rate'],CONFIG['insertions'],acked,current_visible())
            row['label']=label
            max_backlog_age=max(max_backlog_age,row['oldest_not_visible_age_seconds'])
            append(queue_log,row)
            if row['oldest_not_visible_age_seconds']>CONFIG['max_freshness_seconds']:
                raise RuntimeError('Observed offered-to-visible backlog age exceeded900s')
        def await_ack(generation):
            started=time.monotonic_ns()
            while True:
                check_reader();sample('await_previous_bank_close')
                p=WORK/'reader-ack.json'
                if p.exists():
                    ack=json.loads(p.read_text())
                    if ack['generation']>=generation:
                        assert ack['generation']==generation
                        return ack
                assert time.monotonic_ns()-started<900_000_000_000, 'Reader generation activation timeout'
                time.sleep(.05)
        def make_export(cycle):
            generation=cycle+1;bank=bank_root/f'bank{cycle%2}'
            if cycle:
                prior=await_ack(generation-1)
                if cycle>=2:
                    assert prior['closed_bank']==str(bank) and prior['closed_generation']==generation-2
            if (bank/'generation.pending').exists():raise RuntimeError('Refuse pending failed bank')
            prior_files=bank_files(bank);copy_schema(bank)
            drain_started=time.monotonic_ns();index.flush_fission();drain_ended=time.monotonic_ns()
            checkpoint_before=index.stats()
            assert checkpoint_before['fission']['pending_cells']==checkpoint_before['fission']['preparing']==0
            writer_path=Path(CONFIG['live'])
            checkpoint_inputs={name:identity(writer_path/name) for name in ('live.log','fission.codes','fission.state')}
            checkpoint_started=time.monotonic_ns()
            try:
                index.pack_live()
            except BaseException as exc:
                publish(WORK/f'writer-checkpoint-failed-{generation:04d}.json',{
                    'generation':generation,'cycle':cycle,'started_ns':checkpoint_started,
                    'ended_ns':time.monotonic_ns(),'before':checkpoint_before,
                    'inputs':checkpoint_inputs,'error':repr(exc),'memory':limits()})
                raise
            checkpoint_ended=time.monotonic_ns()
            state=index.stats()
            for name in ('allocated_count','active_count','deleted_count','journal_bytes','idempotency_records'):
                assert state[name]==checkpoint_before[name], ('checkpoint logical mutation',name)
            for name in ('cells','splits','rewritten','records','largest_cell','arena_bytes','max_cells','pending_cells','preparing'):
                assert state['fission'][name]==checkpoint_before['fission'][name], ('checkpoint topology mutation',name)
            checkpoint_outputs={name:identity(writer_path/name) for name in ('live.log','fission.codes','fission.state')}
            for name in ('live.log','fission.codes'):
                for field in ('device','inode','bytes'):
                    assert checkpoint_outputs[name][field]==checkpoint_inputs[name][field], (name,field)
            with (writer_path/'fission.state').open('rb') as prepared:
                checkpoint_header=struct.unpack('<16Q',prepared.read(128))
            assert checkpoint_header[0]==0x314e4f4953534946 and checkpoint_header[1]==2
            assert checkpoint_header[5]==state['journal_bytes']
            assert checkpoint_header[3:5]==tuple(checkpoint_outputs['live.log'][k] for k in ('device','inode'))
            assert checkpoint_header[6:8]==tuple(checkpoint_outputs['fission.codes'][k] for k in ('device','inode'))
            checkpoint={'generation':generation,'cycle':cycle,'started_ns':checkpoint_started,
                'ended_ns':checkpoint_ended,'wall_seconds':(checkpoint_ended-checkpoint_started)/1e9,
                'before':checkpoint_before,'after':state,'inputs':checkpoint_inputs,'outputs':checkpoint_outputs,
                'source_state_sha256':sha(writer_path/'fission.state'),'header':list(checkpoint_header),
                'purpose':'Persist writer topology and enable retired arena run reuse; does not shrink arena high-water size.',
                'included_in_offered_clock':t0 is not None,'memory':limits()}
            checkpoint_path=WORK/f'writer-checkpoint-{generation:04d}.json'
            publish(checkpoint_path,checkpoint)
            sample('writer_checkpoint_complete')
            assert state['fission']['pending_cells']==state['fission']['preparing']==0
            try:native=export_generation(index,bank,generation)
            except BaseException as exc:
                evidence={'cycle':cycle,'generation':generation,'bank':str(bank),'prior_files':prior_files,
                    'error':repr(exc),'native':getattr(exc,'export_evidence',None),'time_ns':time.monotonic_ns()}
                publish(WORK/f'export-failed-{generation:04d}.json',evidence)
                raise
            assert native['generation']==generation
            assert native['total_count']==CONFIG['corpus_count']+acked
            assert native['journal_end']==state['journal_bytes'] and native['deleted']==state['deleted_count']
            assert not (bank/'generation.pending').exists()
            files=bank_files(bank)
            small={name:{'bytes':row['bytes'],'sha256':row['sha256']} for name,row in files.items() if 'sha256' in row and name!='live.rows'}
            assert 'generation.seal' in small and 'ordered-fields.json' in small
            with (bank/'live.log').open('rb') as journal:
                journal_header_hex=journal.read(64).hex()
            assert len(journal_header_hex)==128
            manifest={'format':'fission-delayed-generation-v1','generation':generation,'cycle':cycle,
                'bank':str(bank),'insertions':acked,'mutation_events':mutation_count,
                'source_prefix':[0,acked],'native':native,'writer_stats':state,
                'writer_checkpoint':{'path':str(checkpoint_path),'sha256':sha(checkpoint_path),'wall_seconds':checkpoint['wall_seconds']},
                'last_insert_ack_ns':last_ack_ns,'drain_started_ns':drain_started,'drain_ended_ns':drain_ended,
                'checks':list(changed.values()),'prior_bank_files':prior_files,'bank_files_after_export':files,
                'journal_header_hex':journal_header_hex,
                'non_authoritative_reader_rebuilt_files':['live.rows'],
                'small_files':small,'seal_sha256':sha(bank/'generation.seal'),
                'memory':limits(),'completed_ns':time.monotonic_ns()}
            path=generation_dir/f'g{generation:04d}.json';publish(path,manifest)
            command={'generation':generation,'cycle':cycle,'manifest':str(path),'manifest_sha256':sha(path)}
            publish(WORK/'offer.json',command,replace=(WORK/'offer.json').exists())
            append(export_log,command|{'native':native,'time_ns':time.monotonic_ns(),
                'insertions':acked,'mutation_events':mutation_count,
                'writer_checkpoint':{'path':str(checkpoint_path),'sha256':sha(checkpoint_path),'wall_seconds':checkpoint['wall_seconds']}},durable=True)
            exports.append(command);sample('export_complete')
            return manifest
        def mutate(operation,doc,metadata=None,source_id=None):
            nonlocal mutation_count
            sequence=mutation_count+1
            vector=sources.vectors(source_id,1)[0] if source_id is not None else None
            intent={'sequence':sequence,'operation':operation,'id':doc,'metadata':metadata,'source_id':source_id,
                'input_vector_sha256':hashlib.sha256(vector.tobytes()).hexdigest() if vector is not None else None,
                'time_ns':time.monotonic_ns()}
            append(intents,intent,durable=True)
            started=time.monotonic_ns()
            if operation=='update':index.update(doc,vector,metadata)
            elif operation=='metadata':index.set_metadata(doc,metadata)
            elif operation=='delete':index.delete(doc)
            else:raise ValueError(operation)
            ended=time.monotonic_ns();mutation_count+=1
            if doc not in changed:
                source=doc if doc<CONFIG['corpus_count'] else doc-CONFIG['corpus_count']
                changed[doc]={'id':doc,'source_id':source,'metadata':sources.metadata(source)[0],'deleted':False}
            item=changed[doc]
            if operation=='delete':item['deleted']=True
            else:
                item['metadata']=metadata
                if operation=='update':item['source_id']=source_id
            row=intent|{'start_ns':started,'ack_ns':ended,'snapshot':index.stats(),'after':dict(item)}
            append(mutations,row,durable=True);sample('mutation_ack')
        def cycle_mutations(cycle):
            first=(cycle-1)*CONFIG['rows_per_cycle'];where=cases[validation[(cycle-1)%64]]['where']
            inside={'bench_group2':where['bench_group2'],'published_at':where['published_at']['gte']+cycle}
            outside={'bench_group2':'g1' if inside['bench_group2']=='g0' else 'g0','published_at':where['published_at']['lt']}
            frozen=(cycle-1)*4
            live=CONFIG['corpus_count']+first
            for offset,root in enumerate((frozen,live)):
                mutate('metadata',root,inside)
                mutate('update',root+1,outside,source_id=2_000_000+cycle*7919+offset*11)
                mutate('delete',root+2)
                mutate('delete',root+2)
            source_id=first+2;doc=live+2;state=index.stats();started=time.monotonic_ns()
            retry=index.insert(sources.vectors(source_id,1)[0],sources.metadata(source_id)[0],
                idempotency_key=f'delayed-113m-{source_id}')
            assert retry==doc and index.stats()['journal_bytes']==state['journal_bytes']
            rejected=False
            try:index.update(doc,sources.vectors(10,1)[0],inside)
            except OSError:rejected=True
            assert rejected and index.stats()['journal_bytes']==state['journal_bytes']
            append(mutations,{'operation':'idempotency_and_no_resurrection_check','cycle':cycle,'id':doc,
                'start_ns':started,'end_ns':time.monotonic_ns(),'journal_bytes':state['journal_bytes'],
                'retry_id':int(retry),'update_deleted_rejected':rejected},durable=True)
        try:
            index=open_index();opening=index._experiment_open_seconds;preparation=index._experiment_routing_prepare
            before_routing=route_stats(index)
            assert index.count==CONFIG['corpus_count'] and not index.deleted_count
            make_export(0)
            reader=subprocess.Popen([sys.executable,str(HERE/'reader.py')],stdout=child_log,stderr=subprocess.STDOUT,
                env=os.environ.copy())
            ready_started=time.monotonic_ns()
            while not (WORK/'reader-ready.json').exists():
                check_reader();assert time.monotonic_ns()-ready_started<900_000_000_000;time.sleep(.05)
            await_ack(1)
            t0=time.monotonic_ns()
            publish(WORK/'clock.json',{'t0_ns':t0,'rate':CONFIG['offered_rate'],'insertions':CONFIG['insertions'],
                'arrival_contract':'row i arrives at t0+ceil((i+1)*1e9/rate)',
                'source_queue':'immutable source-backed synthetic arrivals; not an external durable queue'})
            for first in range(0,CONFIG['insertions'],256):
                check_reader()
                due=arrival_ns(first+255,t0,CONFIG['offered_rate'])
                wait_until(due,check=check_reader)
                source_started=time.monotonic_ns()
                vectors=sources.vectors(first,256);metadata=sources.metadata(first,256)
                source_ended=time.monotonic_ns()
                started=time.monotonic_ns()
                ids=index.insert_batch(vectors,metadata,
                    idempotency_keys=[f'delayed-113m-{i}' for i in range(first,first+256)],group_commit=True)
                ended=time.monotonic_ns()
                assert list(map(int,ids))==list(range(CONFIG['corpus_count']+first,CONFIG['corpus_count']+first+256))
                acked=first+256;last_ack_ns=ended;state=index.stats()
                row={'operation':'insert_batch','sequence':first//256,'source_first':first,'count':256,
                    'ids_first':int(ids[0]),'arrival_first_ns':arrival_ns(first,t0,CONFIG['offered_rate']),
                    'arrival_last_ns':due,'start_ns':started,'ack_ns':ended,'ack_ms':(ended-started)/1e6,
                    'source_read_ms':(source_ended-source_started)/1e6,'snapshot':state,
                    'routing_cumulative':route_stats(index)}
                append(batches,row,durable=(acked%4096==0));receipts.append(row['ack_ms'])
                sample('batch_ack')
                if acked%CONFIG['rows_per_cycle']==0:
                    cycle=acked//CONFIG['rows_per_cycle']
                    cycle_ack_lateness.append({'cycle':cycle,'last_batch_ack_ns':ended,'last_arrival_ns':due,'lateness_seconds':(ended-due)/1e9})
                    cycle_mutations(cycle);make_export(cycle)
                if acked%4096==0:
                    assert shutil.disk_usage(WORK).free>=CONFIG['min_free_disk_bytes']
                    publish(WORK/'progress.json',{'inserted':acked,'mutation_events':mutation_count,
                        'generation_exports':len(exports),'memory':limits(),'time_ns':time.monotonic_ns()},replace=(WORK/'progress.json').exists())
            os.fsync(batches.fileno());await_ack(CONFIG['cycles']+1)
            while not (WORK/f'first-response-{CONFIG["cycles"]+1:04d}.json').exists():
                check_reader();sample('await_final_response');time.sleep(.05)
            final_visible=json.loads((WORK/f'first-response-{CONFIG["cycles"]+1:04d}.json').read_text())
            assert final_visible['visible_insertions']==CONFIG['insertions']
            final_stats=index.stats();after_routing=route_stats(index)
            publish(WORK/'STOP',{'time_ns':time.monotonic_ns()})
            reader.wait(timeout=900);assert reader.returncode==0
            reader_report=json.loads((WORK/'reader-report.json').read_text())
            assert reader_report['status']=='complete'
            sample('complete')
            rows=[json.loads(line) for line in (WORK/'queries.jsonl').read_text().splitlines()]
            active=[r for r in rows if t0<=r['start_ns']<=final_visible['time_ns']]
            assert active and {r['ordinal'] for r in active}==set(validation)
            for generation in range(1,CONFIG['cycles']+2):
                assert {r['ordinal'] for r in rows if r['generation']==generation}==set(validation)
            elapsed=(final_visible['time_ns']-t0)/1e9
            report={'status':'complete_pending_independent_audit','trial':CONFIG['trial'],
                'frozen_base_count':CONFIG['corpus_count'],'source_insertions':CONFIG['insertions'],
                'mutation_calls':mutation_count,'idempotent_retries':CONFIG['cycles'],
                'publication_cycles':CONFIG['cycles'],'offered_vectors_per_second':CONFIG['offered_rate'],
                'cycle_last_ack_lateness':cycle_ack_lateness,
                'cycle_catchup_limit_seconds':CONFIG['cycle_ack_catchup_seconds'],
                'caught_up_at_every_cycle_end':all(r['lateness_seconds']<=CONFIG['cycle_ack_catchup_seconds'] for r in cycle_ack_lateness),
                'clock_t0_ns':t0,'last_insert_ack_ns':last_ack_ns,'final_first_response_ns':final_visible['time_ns'],
                'opening_seconds_outside_offered_interval':opening,'routing_preparation':preparation,
                'offered_window_seconds':CONFIG['insertions']/CONFIG['offered_rate'],
                'ack_completion_seconds':(last_ack_ns-t0)/1e9,
                'offered_to_final_visibility_seconds':elapsed,
                'vectors_per_second_including_final_publication_drain':CONFIG['insertions']/elapsed,
                'maximum_sampled_oldest_not_visible_age_seconds':max_backlog_age,
                'final_backlog':backlog(time.monotonic_ns(),t0,CONFIG['offered_rate'],CONFIG['insertions'],acked,current_visible()),
                'batch_native_ack':distribution(receipts),'queries_in_offered_to_final_visibility_interval':len(active),
                'query_latency_in_offered_to_final_visibility_interval':distribution([r['total_ms'] for r in active]),
                'p95_strict_under400ms':distribution([r['total_ms'] for r in active])['p95_ms']<400,
                'maximum_inter_response_gap_ms':reader_report['maximum_inter_response_gap_ms'],
                'routing_before':before_routing,'routing_after':after_routing,'final_writer_stats':final_stats,
                'memory':limits(),'independent_oracle':'pending','freshness_exact_audit':'pending',
                'scope':'same-host two-process prepared-generation experiment; no external durable arrival queue; no remote transfer; no1Bqualification',
                'reader_open_limitation':'Logical journal replay and derived-row work remain; native prepared Fission load/replay/rebuild counters are recorded for every generation.'}
            publish(WORK/'report.json',report)
            print(json.dumps(report,allow_nan=False),flush=True)
        finally:
            if reader is not None and reader.poll() is None:
                reader.terminate()
                try:reader.wait(timeout=30)
                except subprocess.TimeoutExpired:reader.kill();reader.wait(timeout=30)
            if index is not None:index.close()
            sources.close();child_log.close()
    after=[identity(p) for p in source_paths()]
    assert before==after, 'Immutable source identity changed'
    publish(WORK/'source-identities-after.json',after)
    reader_returncode=None if reader is None else reader.poll()
    assert reader is not None and reader_returncode==0
    child_pids=sorted({int(pid) for task in Path('/proc/self/task').iterdir()
        for pid in (task/'children').read_text().split()})
    assert not child_pids, 'Live child remains after reader shutdown'
    publish(WORK/'terminal-memory.json',{'time_ns':time.monotonic_ns(),
        'after_writer_close':True,'writer_closed':True,'sources_closed':True,
        'source_identity_verified':True,'reader_pid':reader.pid,
        'reader_returncode':reader_returncode,'reader_exited':True,
        'live_child_pids':child_pids,'memory':limits()})

if __name__=='__main__':
    try:
        with (WORK/'run.lock').open('x') as lock:
            fcntl.flock(lock.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
            main()
    except BaseException as exc:
        publish(WORK/'failed.json',{'error':repr(exc),'time_ns':time.monotonic_ns(),'traceback':traceback.format_exc()})
        raise
