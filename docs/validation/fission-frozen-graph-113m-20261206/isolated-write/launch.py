"""Explicit optional diagnostic launch, strictly after the main campaign stops."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time

HERE=Path(__file__).resolve().parent
CAMPAIGN=HERE.parent
ROOT=CAMPAIGN.parents[1]
PHASES={'initialize':[CAMPAIGN/'initialize.py'],'ingestion':[HERE/'ingest.py'],
        'journal-audit':[CAMPAIGN/'audit_ingest_journal.py']}
PROPERTIES='MainPID,InvocationID,ActiveState,SubState,Result,ExecMainCode,ExecMainStatus,ControlGroup,MemoryMax,MemorySwapMax,AllowedCPUs,CPUAffinity'


def sha(path):return hashlib.sha256(Path(path).read_bytes()).hexdigest()

def publish(path,value):
    with path.open('x') as out:
        json.dump(value,out,indent=2);out.write('\n');out.flush();os.fsync(out.fileno())


def main():
    p=argparse.ArgumentParser();p.add_argument('phase',choices=PHASES);a=p.parse_args()
    config=json.loads((HERE/'config.json').read_text());manifest=json.loads((HERE/'prepared.json').read_text())
    assert sha(HERE/'config.json')==manifest['config_sha256']
    for path,expected in manifest['sources'].items():assert sha(path)==expected,path
    campaign=json.loads((CAMPAIGN/'campaign.json').read_text())
    assert sha(config['native_library'])==campaign['native_library_sha256']==config['native_library_sha256']
    for name,value in campaign['runner_sources'].items():assert sha(CAMPAIGN/name)==value,name
    for path,value in campaign['python_binding_sources'].items():assert sha(path)==value,path
    # The diagnostic cannot overlap or replace any ABBA or oracle phase.
    for run in campaign['runs']:
        directory=CAMPAIGN/'runs'/run['name']
        for phase in ('ingestion','oracle','journal-audit'):
            assert (directory/f'final-{phase}-a1.json').exists(),f'ABBA phase not complete: {run["name"]}/{phase}'
    active=subprocess.check_output(['systemctl','--user','list-units','--plain','--no-legend','--state=running','fission-frozen113m-*'],text=True)
    assert not active.strip(),active
    controller=json.loads((CAMPAIGN/'controller-launch.json').read_text())
    controller_unit=controller.get('unit')
    if controller_unit:
        state=subprocess.check_output(['systemctl','--user','show',controller_unit,'--property=SubState','--value'],text=True).strip()
        assert state!='running', 'Main controller still running'
    prerequisite={'ingestion':'initialization.json','journal-audit':'ingestion/report.json'}
    if a.phase in prerequisite:assert (HERE/prerequisite[a.phase]).exists()
    unit=f'fission-frozen113m-isolated-write-{a.phase}-20261206-a1.service'
    evidence=HERE/f'launch-{a.phase}-a1.json';assert not evidence.exists()
    load=subprocess.check_output(['systemctl','--user','show',unit,'--property=LoadState','--value'],text=True).strip()
    assert load=='not-found',load
    paths=[Path(config['base']),Path(config['residual'])/'res512.bin']
    paths += [Path(config['index'])/name for name in ('anchors.bin','offs.bin','scale.bin')]
    live=Path(config['live'])
    if live.exists():paths += [p for p in live.iterdir() if p.is_file() and p.name!='live.lock']
    evicted=[]
    for path in paths:
        fd=os.open(path,os.O_RDONLY)
        try:
            started=time.monotonic();os.posix_fadvise(fd,0,0,os.POSIX_FADV_DONTNEED)
            evicted.append({'path':str(path),'seconds':time.monotonic()-started,'method':'POSIX_FADV_DONTNEED request'})
        finally:os.close(fd)
    log=HERE/f'{a.phase}-a1.log'
    command=['systemd-run','--user','--unit='+unit,'--property=Type=exec','--property=RemainAfterExit=yes',
        '--property=MemoryMax=2000000000','--property=MemorySwapMax=0','--property=AllowedCPUs=5 6',
        '--property=CPUAffinity=5 6','--property=RuntimeMaxSec=3600','--property=WorkingDirectory='+str(ROOT),
        '--property=StandardOutput=append:'+str(log),'--property=StandardError=append:'+str(log),
        '--setenv=PYTHONPATH='+str(ROOT/'scripts'),'--setenv=FISSIONDB_ANCHOR_LIBRARY='+config['native_library'],
        '--setenv=FISSION_GRAPH_RUN_DIR='+str(HERE),'--setenv=OPENBLAS_NUM_THREADS=1',
        '--setenv=OMP_NUM_THREADS=1','--setenv=FISSIONDB_INGEST_THREADS=1','/usr/bin/python3',str(PHASES[a.phase][0])]
    publish(evidence,{'unit':unit,'phase':a.phase,'command':command,'cache_preparation':evicted,
        'prepared_sha256':sha(HERE/'prepared.json'),'diagnostic':'write-only, separate from ABBA'})
    result=subprocess.run(command,capture_output=True,text=True)
    print(result.stdout+result.stderr,end='');assert result.returncode==0
    raw=subprocess.check_output(['systemctl','--user','show',unit,'--property='+PROPERTIES],text=True)
    properties=dict(line.split('=',1) for line in raw.splitlines() if '=' in line)
    publish(HERE/f'started-{a.phase}-a1.json',{'unit':unit,'properties':properties})
    print(json.dumps(properties),flush=True)

if __name__=='__main__':main()
