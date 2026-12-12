"""Run two sequential 4GB read-only equivalence children after the main campaign.

This launcher waits for the recorded main controller, then preserves unique
launch/start/final service proofs. It never resumes or repeats a partial run.
"""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time

HERE=Path(__file__).resolve().parent
ROOT=HERE.parents[1]
OUTPUT=HERE/'same-snapshot'
RUN=HERE/'runs/run2-graph-mask'
PROPS='MainPID,InvocationID,ActiveState,SubState,Result,ExecMainCode,ExecMainStatus,ControlGroup,MemoryMax,MemorySwapMax,AllowedCPUs,CPUAffinity'


def sha(path):
    out=hashlib.sha256()
    with Path(path).open('rb') as stream:
        while block:=stream.read(1024*1024):out.update(block)
    return out.hexdigest()


def save(path,value):
    with path.open('x') as out:
        json.dump(value,out,indent=2,allow_nan=False);out.write('\n');out.flush();os.fsync(out.fileno())


def props(unit):
    raw=subprocess.check_output(['systemctl','--user','show',unit,'--property='+PROPS],text=True)
    return dict(row.split('=',1) for row in raw.splitlines() if '=' in row)


def wait_main():
    controller=json.loads((HERE/'controller-launch.json').read_text());unit=controller['unit']
    initial=props(unit)
    while True:
        state=props(unit)
        assert state['InvocationID']==initial['InvocationID']
        if state['SubState']!='running' and state['MainPID']=='0':break
        time.sleep(5)
    assert state['Result']=='success' and state['ExecMainStatus']=='0',state
    for phase in ('recovery','ann-crud'):
        proof=json.loads((RUN/f'final-{phase}-a1.json').read_text())
        assert proof['properties']['Result']=='success' and proof['properties']['ExecMainStatus']=='0'
    assert json.loads((RUN/'ann-crud/report.json').read_text())['status']=='pass'
    return {'unit':unit,'properties':state,'launch_sha256':sha(HERE/'controller-launch.json')}


def launch(mode,library,library_sha,config):
    assert sha(library)==library_sha
    unit=f'fission-live4gb113m-paired-{mode}-20261206-a1.service'
    load=subprocess.check_output(['systemctl','--user','show',unit,'--property=LoadState','--value'],text=True).strip()
    assert load=='not-found',load
    active=subprocess.check_output(['systemctl','--user','list-units','--plain','--no-legend','--state=running',
        'fission-live4gb113m-run*','fission-live4gb113m-paired-*','fission-frozen113m-run*','fission-frozen113m-isolated-*'],text=True)
    assert not active.strip(),active
    evicted=[]
    paths=[Path(config['base']),Path(config['residual'])/'res512.bin']
    paths += [Path(config['index'])/name for name in ('anchors.bin','offs.bin','scale.bin')]
    paths += [p for p in Path(config['live']).iterdir() if p.is_file() and p.name!='live.lock']
    for path in paths:
        fd=os.open(path,os.O_RDONLY)
        try:
            started=time.monotonic();os.posix_fadvise(fd,0,0,os.POSIX_FADV_DONTNEED)
            evicted.append({'path':str(path),'seconds':time.monotonic()-started,'method':'POSIX_FADV_DONTNEED request'})
        finally:os.close(fd)
    command=['systemd-run','--user','--unit='+unit,'--property=Type=exec','--property=RemainAfterExit=yes',
        '--property=MemoryMax=4000000000','--property=MemorySwapMax=0','--property=AllowedCPUs=5 6',
        '--property=CPUAffinity=5 6','--property=RuntimeMaxSec=1800','--property=WorkingDirectory='+str(ROOT),
        '--property=StandardOutput=append:'+str(OUTPUT/f'{mode}.log'),
        '--property=StandardError=append:'+str(OUTPUT/f'{mode}.log'),
        '--setenv=PYTHONPATH='+str(ROOT/'scripts'),'--setenv=FISSIONDB_ANCHOR_LIBRARY='+str(library),
        '--setenv=FISSION_LIVE_4GB_RUN_DIR='+str(RUN),'--setenv=OPENBLAS_NUM_THREADS=1',
        '--setenv=OMP_NUM_THREADS=1','--setenv=FISSIONDB_INGEST_THREADS=1',
        '/usr/bin/python3',str(HERE/'same_snapshot.py'),mode]
    sources=[HERE/'same_snapshot.py',HERE/'launch_same_snapshot.py',RUN/'config.json',HERE/'campaign.json',library]
    save(OUTPUT/f'launch-{mode}.json',{'unit':unit,'mode':mode,'command':command,'cache_preparation':evicted,
        'sources':{str(p):sha(p) for p in sources}})
    result=subprocess.run(command,capture_output=True,text=True)
    print(result.stdout+result.stderr,end='');assert result.returncode==0
    initial=props(unit);save(OUTPUT/f'started-{mode}.json',{'unit':unit,'properties':initial})
    while True:
        state=props(unit);assert state['InvocationID']==initial['InvocationID']
        if state['SubState']!='running' and state['MainPID']=='0':break
        time.sleep(2)
    save(OUTPUT/f'final-{mode}.json',{'unit':unit,'properties':state})
    assert state['Result']=='success' and state['ExecMainStatus']=='0',state
    report=json.loads((OUTPUT/mode/'report.json').read_text());assert report['status']=='pass'
    assert report['native_library_sha256']==library_sha
    return report


def compare(reports):
    raw=[]
    for mode in ('unmasked','masked'):
        path=OUTPUT/mode/'queries.jsonl';assert sha(path)==reports[mode]['raw_sha256']
        raw.append([json.loads(line) for line in path.read_text().splitlines()])
    assert len(raw[0])==len(raw[1])==88
    differences=[]
    same_fields=('sequence','kind','ordinal','query_id','target_id','predicate_ordinal','where','top_k',
                 'vector_revision','purpose','query_vector_sha256','ids','score_float32_bits','snapshot','entries','bytes','probes')
    for i,(plain,masked) in enumerate(zip(*raw)):
        for field in same_fields:
            if plain.get(field)!=masked.get(field):differences.append({'sequence':i,'field':field})
    logical=reports['unmasked']['logical_counters_before'];journal=reports['unmasked']['journal_sha256_before']
    for mode,report in reports.items():
        assert report['logical_counters_before']==report['logical_counters_after']==logical
        assert report['journal_sha256_before']==report['journal_sha256_after']==journal
        assert report['graph_builds']==0
    assert reports['unmasked']['source_hashes_before_and_after']==reports['masked']['source_hashes_before_and_after']
    assert reports['unmasked']['mask_stats_final'] is None
    mask=reports['masked']['mask_stats_final']
    assert mask['mask_queries']==88 and mask['mask_checked_entries']>0
    assert mask['budget_fallback_filtered_queries']==mask['unfiltered_queries']==mask['roaring_checked_entries']==0
    result={'status':'pass' if not differences else 'fail','scope':'Strict old/new binary equivalence on one final 113M+live CRUD snapshot',
        'queries':88,'validation_queries':64,'crud_self_queries':24,'distinct_native_libraries':True,
        'identical_ordered_ids_and_float32_score_bits':not any(d['field'] in ('ids','score_float32_bits') for d in differences),
        'identical_query_inputs_snapshots_and_scan_counts':not differences,'differences':differences,
        'all_88_queries_used_mask_without_fallback':True,'graph_builds':0,'explicit_mutations':0,
        'journal_sha256':journal,'journal_unchanged_across_both_children':True,'logical_counters':logical,
        'mask_stats_final':mask,'child_reports':{mode:{'path':str(OUTPUT/mode/'report.json'),
            'sha256':sha(OUTPUT/mode/'report.json'),'native_library_sha256':report['native_library_sha256'],
            'memory':report['memory']} for mode,report in reports.items()},
        'served_latency_claim':False,'recall_claim':False,'one_billion_qualification':False}
    save(OUTPUT/'report.json',result)
    print(json.dumps(result),flush=True)
    assert result['status']=='pass',differences


def main():
    with (HERE/'same-snapshot.lock').open('a') as lock:
        fcntl.flock(lock.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        dependency=wait_main()
        campaign=json.loads((HERE/'campaign.json').read_text())
        for name,expected in campaign['runner_sources'].items():assert sha(HERE/name)==expected,name
        for path,expected in campaign['python_binding_sources'].items():assert sha(path)==expected,path
        for path,expected in campaign['read_only_shared_source_hashes'].items():assert sha(path)==expected,path
        config=json.loads((RUN/'config.json').read_text())
        libraries={}
        for mode,run_name in (('unmasked','run1-graph-only'),('masked','run2-graph-mask')):
            entry=next(row for row in campaign['runs'] if row['name']==run_name)
            path=HERE/'runs'/run_name/'config.json';assert sha(path)==entry['config_sha256']
            run=json.loads(path.read_text());libraries[mode]=(Path(run['native_library']),entry['native_library_sha256'])
        OUTPUT.mkdir(exist_ok=False)
        save(OUTPUT/'prerequisite.json',dependency)
        reports={mode:launch(mode,*libraries[mode],config) for mode in ('unmasked','masked')}
        compare(reports)

if __name__=='__main__':main()
