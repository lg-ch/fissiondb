"""Start one new, bounded phase; never repeat or overwrite an existing attempt."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time

HERE=Path(__file__).resolve().parent
ROOT=HERE.parents[1]
PHASES={'initialize':['initialize.py'],'ingestion':['ingest.py'],'oracle':['live_oracle.py'],
        'journal-audit':['audit_ingest_journal.py'],'mutations':['mutations.py','worker'],
        'recovery':['mutations.py','recovery'],'ann-crud':['ann_crud.py']}
PROPERTIES='MainPID,InvocationID,ActiveState,SubState,Result,ExecMainCode,ExecMainStatus,ControlGroup,MemoryMax,MemorySwapMax,AllowedCPUs,CPUAffinity,ExecMainStartTimestamp,ExecMainExitTimestamp'


def sha(path):return hashlib.sha256(Path(path).read_bytes()).hexdigest()

def props(unit):
    raw=subprocess.check_output(['systemctl','--user','show',unit,'--property='+PROPERTIES],text=True)
    return dict(line.split('=',1) for line in raw.splitlines() if '=' in line)


def publish(path,value):
    with path.open('x') as out:
        json.dump(value,out,indent=2);out.write('\n');out.flush();os.fsync(out.fileno())


def main():
    p=argparse.ArgumentParser();p.add_argument('run');p.add_argument('phase',choices=PHASES)
    p.add_argument('--attempt',type=int,default=1);a=p.parse_args()
    from prior_campaign import check as prior_ready
    assert prior_ready() is not None, 'Existing 2GB jobs still running'
    campaign=json.loads((HERE/'campaign.json').read_text())
    entries=[row for row in campaign['runs'] if row['name']==a.run];assert len(entries)==1
    run=HERE/'runs'/a.run;config=json.loads((run/'config.json').read_text())
    assert sha(run/'config.json')==entries[0]['config_sha256']
    library=Path(config['native_library']);assert sha(library)==config['native_library_sha256']==entries[0]['native_library_sha256']
    profile=config['profile_evidence'];assert sha(profile['path'])==profile['sha256']
    for path,value in campaign['read_only_shared_source_hashes'].items():assert sha(path)==value, f'Changed shared source: {path}'
    for path,value in campaign.get('python_binding_sources',{}).items():assert sha(path)==value, f'Changed Python binding: {path}'
    for name,value in campaign.get('runner_sources',{}).items():assert sha(HERE/name)==value, f'Changed runner: {name}'
    prerequisite={'ingestion':'initialization.json','oracle':'ingestion/report.json',
        'journal-audit':'ingestion/report.json','mutations':'ingestion/audit.json',
        'recovery':'mutations/crash-controller.json','ann-crud':'mutations/recovery/report.json'}
    if a.phase in prerequisite:assert (run/prerequisite[a.phase]).is_file()
    if a.phase=='mutations':assert config['mode']=='graph-mask' and a.run=='run2-graph-mask'
    assert a.attempt>=1
    unit=f'fission-live4gb113m-{a.run}-{a.phase}-20261206-a{a.attempt}.service'
    evidence=run/f'launch-{a.phase}-a{a.attempt}.json';assert not evidence.exists()
    load=subprocess.check_output(['systemctl','--user','show',unit,'--property=LoadState','--value'],text=True).strip()
    assert load=='not-found',load
    # Prevent any overlapping phases of this campaign, including resumed attempts.
    active=subprocess.check_output(['systemctl','--user','list-units','--plain','--no-legend','--state=running','fission-live4gb113m-run*'],text=True)
    assert not active.strip(),active
    evicted=[]
    paths=[Path(config['base']),Path(config['residual'])/'res512.bin']
    paths += [Path(config['index'])/name for name in ('anchors.bin','offs.bin','scale.bin')]
    live=Path(config['live'])
    if live.exists():paths += [p for p in live.iterdir() if p.is_file() and p.name!='live.lock']
    for path in paths:
        fd=os.open(path,os.O_RDONLY)
        try:
            started=time.monotonic();os.posix_fadvise(fd,0,0,os.POSIX_FADV_DONTNEED)
            evicted.append({'path':str(path),'seconds':time.monotonic()-started,'method':'POSIX_FADV_DONTNEED request'})
        finally:os.close(fd)
    command=['systemd-run','--user','--unit='+unit,'--property=Type=exec','--property=RemainAfterExit=yes',
        '--property=MemoryMax=4000000000','--property=MemorySwapMax=0',
        '--property=AllowedCPUs=5 6','--property=CPUAffinity=5 6','--property=RuntimeMaxSec=3600',
        '--property=WorkingDirectory='+str(ROOT),
        '--property=StandardOutput=append:'+str(run/f'{a.phase}-a{a.attempt}.log'),
        '--property=StandardError=append:'+str(run/f'{a.phase}-a{a.attempt}.log'),
        '--setenv=PYTHONPATH='+str(ROOT/'scripts'),'--setenv=FISSIONDB_ANCHOR_LIBRARY='+str(library),
        '--setenv=FISSION_LIVE_4GB_RUN_DIR='+str(run),
        '--setenv=OPENBLAS_NUM_THREADS=1','--setenv=OMP_NUM_THREADS=1','--setenv=FISSIONDB_INGEST_THREADS=1',
        '/usr/bin/python3',str(HERE/PHASES[a.phase][0]),*PHASES[a.phase][1:]]
    sources=[library,run/'config.json',HERE/'campaign.json',Path(config['truth']),Path(config['cases']),Path(config['normalizer_library'])]
    sources += list(HERE.glob('*.py'))
    publish(evidence,{'unit':unit,'phase':a.phase,'run':a.run,'attempt':a.attempt,'command':command,
        'cache_preparation':evicted,'sources':[{'path':str(p),'sha256':sha(p)} for p in sources]})
    result=subprocess.run(command,capture_output=True,text=True)
    print(result.stdout+result.stderr,end='');assert result.returncode==0
    record=props(unit);publish(run/f'started-{a.phase}-a{a.attempt}.json',{'unit':unit,'properties':record})
    print(json.dumps(record),flush=True)

if __name__=='__main__':main()
