import os,sys,time,json,shutil,subprocess,fcntl,traceback,hashlib,struct
from pathlib import Path
ROOT=Path('/home/chatelet/.codex/worktrees/0e30/FissionDB');sys.path.insert(0,str(ROOT/'experiments/ingest_graph'))
from resume_benchmark import atom,wait_idle,metadata,rebind_checkpoint,sha
out=Path('/home/chatelet/fission-ingest-graph-ab-10m-20261025');cfg=json.loads((out/'config.json').read_text());source=Path(cfg['collection_source']);dest=out/'collection'
lock=(source/'live/live.lock').open('rb');fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
original=json.loads((out/'source-manifest.json').read_text());assert metadata(source)==original['files']
initial_payload=json.loads((out/'copy-1.json').read_text())['checkpoint']['cell_payload_sha256']
state=(dest/'live/fission.state').read_bytes();assert struct.unpack_from('<16Q',state)[15]==cfg['base_rows'];assert hashlib.sha256(state[128:-8]).hexdigest()==initial_payload
atom(out/'recovery-start.json',dict(reuse_pristine_copy=True,cell_payload_sha256=initial_payload,excluded_timing_runs=[0],planned_valid_runs=[1,2,3,4],runner_sha256=sha(ROOT/'experiments/ingest_graph/resume_benchmark.py')))
runs=[]
try:
 for run in range(1,5):
    mode=cfg['order'][run]
    def progress(**kw):atom(out/'progress.json',dict(phase='waiting_for_idle_host',run=run,mode=mode,**kw))
    wait_idle(progress)
    if run>1:
        assert (out/f'{run-1}-{cfg["order"][run-1]}/report.json').exists()
        assert dest.parent==out and not dest.is_symlink();shutil.rmtree(dest)
        files={k:v for k,v in original['files'].items() if k!='live/live.rows'}
        assert shutil.disk_usage(out).free>sum(v['size'] for v in original['files'].values())+cfg['free_reserve_bytes']
        atom(out/'progress.json',dict(phase='copying',run=run,mode=mode,derived_rows_omitted=True));t=time.monotonic();dest.mkdir()
        for name,item in files.items():
            src=source/name;p=dest/name;p.parent.mkdir(parents=True,exist_ok=True)
            subprocess.run(['cp','--reflink=never','--sparse=always','--no-preserve=ownership,mode',str(src),str(p)],check=True)
            s=p.stat();assert s.st_size==item['size'] and (s.st_dev,s.st_ino)!=(item['device'],item['inode'])
            with p.open('rb') as f:os.fsync(f.fileno());os.posix_fadvise(f.fileno(),0,0,os.POSIX_FADV_DONTNEED)
        cp=rebind_checkpoint(dest);assert cp['cell_payload_sha256']==initial_payload
        atom(out/f'copy-{run}.json',dict(seconds=time.monotonic()-t,checkpoint=cp,files=metadata(dest),derived_live_rows_omitted=True,note='Engine unconditionally truncates/rebuilds live.rows at opening. Authoritative log, codes and checkpoint copied unchanged.'))
    assert metadata(source)==original['files']
    unit=out.name+f'-recovery-{run}-{mode}'
    command=['systemd-run','--user','--quiet','--wait','--pipe','--unit='+unit,'-p','MemoryMax='+str(cfg['memory_max']),'-p','MemorySwapMax=0','-p','IOAccounting=yes','-p','RuntimeMaxSec=5400','-p','WorkingDirectory='+str(ROOT),'--setenv=FISSIONDB_ANCHOR_LIBRARY='+str(out/(mode+'.so')),'--setenv=FISSIONDB_INGEST_THREADS=1',sys.executable,str(ROOT/'experiments/ingest_graph/resume_benchmark.py'),'--output',str(out),'--worker',str(run)]
    with (out/f'{run}-{mode}.log').open('x') as log:subprocess.run(command,stdout=log,stderr=subprocess.STDOUT,check=True)
    assert metadata(source)==original['files'] and sha(source/'live/fission.state')==original['checkpoint_sha256']
    r=json.loads((out/f'{run}-{mode}/report.json').read_text());runs.append(r)
    atom(out/'clean-progress.json',dict(completed=[dict(run=r['run'],mode=r['mode'],valid=r['ingestion_timing_valid'],seconds=r['ingestion_including_drain_seconds'],vectors_per_second=r['drained_vectors_per_second'],search=r['after']) for r in runs]))
    print(json.dumps(dict(run=run,mode=mode,valid=r['ingestion_timing_valid'],seconds=r['ingestion_including_drain_seconds'],vectors_per_second=r['drained_vectors_per_second'],search=r['after'])),flush=True)
 def initial(i):
    return [(r['query'],r['ids'],r['scores'],r['stats']['entries']) for r in map(json.loads,(out/f'{i}-{cfg["order"][i]}/before.jsonl').read_text().splitlines())]
 assert all(initial(i)==initial(1) for i in range(2,5))
 assert all(r['ingestion_timing_valid'] for r in runs),'Contaminated run recorded; cannot assert valid timing comparison'
 atom(out/'report-clean.json',dict(runs=runs,excluded_timing_runs=[0],starting_ids_scores_entries_identical=True,source_unchanged=True,order=['graph','scan','graph','scan'],original_campaign_interrupted=True,protocol=cfg))
 atom(out/'progress.json',dict(phase='complete',valid_runs=[1,2,3,4],excluded_timing_runs=[0]))
except BaseException as e:
 atom(out/'recovery-failure.json',dict(error=repr(e),traceback=traceback.format_exc()));raise
