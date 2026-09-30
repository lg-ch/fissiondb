from pathlib import Path
import json
import subprocess
import time

status=Path('/root/fission-float-release-validation.json')
while True:
    state=json.loads(status.read_text()) if status.exists() else {}
    if state.get('phase')=='failed':raise RuntimeError(state)
    if state.get('phase')=='passed':break
    time.sleep(5)
root=Path('/root/fissiondb-bench/msmarco/results-float-release-20260930')
assert not root.exists(),'Do not overwrite benchmark passes'
root.mkdir()
for pass_id,mode in enumerate(['generic','avx2-fma','avx2-fma','generic'],1):
    (root/'progress.json').write_text(json.dumps(dict(phase='running',pass_id=pass_id,backend=mode)))
    with (root/f'pass{pass_id}.log').open('w') as log:
        subprocess.run(['systemd-run','--quiet','--wait','--pipe','--collect',
            '--unit=fission-float-release-pass'+str(pass_id),
            '--property=MemoryMax=1000000000','--property=MemorySwapMax=0',
            '--property=AllowedCPUs=0','--property=CPUAffinity=0',
            '--setenv=OMP_NUM_THREADS=1','--setenv=OPENBLAS_NUM_THREADS=1',
            '--setenv=FISSIONDB_DISABLE_AVX512=0',
            '--setenv=FISSIONDB_DISABLE_X86_FLOAT='+('1' if mode=='generic' else '0'),
            '/usr/bin/python3','/root/bench_float_release.py','--pass-id',str(pass_id),'--mode',mode],
            stdout=log,stderr=subprocess.STDOUT,check=True)
    report=json.loads((root/f'report-pass{pass_id}.json').read_text())
    print(json.dumps({k:report[k] for k in ['backend','pass_id','p50_ms','p95_ms','recall','mean_stages']}),flush=True)
baseline=[json.loads(x) for x in (root/'rows-pass1.jsonl').read_text().splitlines()]
comparison=[]
for pass_id in (2,3,4):
    rows=[json.loads(x) for x in (root/f'rows-pass{pass_id}.jsonl').read_text().splitlines()]
    assert len(rows)==len(baseline)==600
    for a,b in zip(baseline,rows):
        assert a['query']==b['query']
        assert a['stats']['entries']==b['stats']['entries'] and a['stats']['bytes']==b['stats']['bytes']
    matching=[(a,b) for a,b in zip(baseline,rows) if a['ids']==b['ids']]
    comparison.append(dict(pass_id=pass_id,identical_ids=len(matching),
        max_score_delta_matching=max(abs(x-y) for a,b in matching for x,y in zip(a['scores'],b['scores'])),
        recall_delta=sum(b['recall']-a['recall'] for a,b in zip(baseline,rows))/len(rows)))
(root/'progress.json').write_text(json.dumps(dict(phase='complete',passes=4,comparisons=comparison),indent=2))
print(json.dumps(comparison),flush=True)
