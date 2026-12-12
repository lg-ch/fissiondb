#!/usr/bin/env python3
"""One unique cgroup per topology; completed cases are never replayed."""
import hashlib
import json
from pathlib import Path
import subprocess
import time

HERE=Path(__file__).resolve().parent
ROOT=HERE.parents[2]
LIBRARY=ROOT/'work/fission-delayed-publication-113m-20261206/native-a1/libfission-generation.so'
CASES=[('cpu1-r1-c1-clean-a2','5',1,1),('cpu2-r1-c2','5,6',1,2),('cpu2-r2-c2','5,6',2,2),
       ('cpu4-r1-c4','5,6,7,8',1,4),('cpu4-r2-c4','5,6,7,8',2,4),('cpu4-r4-c4','5,6,7,8',4,4)]


def store(name,value):
    path=HERE/name;tmp=path.with_suffix('.tmp')
    tmp.write_text(json.dumps(value,indent=2)+'\n');tmp.replace(path)


def unit_state(unit):
    raw=subprocess.check_output(['systemctl','--user','show',unit,'-p','MainPID','-p','ActiveState','-p','SubState',
        '-p','Result','-p','ExecMainStatus','-p','InvocationID','-p','MemoryPeak'],text=True)
    return dict(line.split('=',1) for line in raw.splitlines() if '=' in line)


def main():
    prepared=json.loads((HERE/'prepared.json').read_text())
    assert prepared['status']=='complete'
    source_sha=hashlib.sha256((HERE/'run.py').read_bytes()).hexdigest()
    completed=[]
    for name,cpus,replicas,clients in CASES:
        unit='fission-topology113m-'+name+'-20261206-a1'
        report=HERE/name/'report.json'
        if report.exists():
            data=json.loads(report.read_text())
            assert data['status']=='complete' and data['code_sha256']==source_sha
            while unit_state(unit).get('MainPID','0')!='0':time.sleep(2)
            state=unit_state(unit)
            if state.get('Result')!='success' or state.get('ExecMainStatus')!='0':
                raise RuntimeError('Completed report has failed terminal service: '+name)
            store(name+'-unit-final.json',state)
            if not (HERE/name/'terminal-memory.json').exists():raise RuntimeError('Terminal memory evidence missing')
            completed.append(data);continue
        if (HERE/name).exists():raise RuntimeError('Incomplete prior attempt is preserved: '+name)
        if hashlib.sha256((HERE/'run.py').read_bytes()).hexdigest()!=source_sha:raise RuntimeError('Measured runner changed')
        count=len(cpus.split(',')); log=HERE/(name+'.log')
        command=['systemd-run','--user','--unit='+unit,'--property=RemainAfterExit=yes',
            '--property=MemoryMax=4000000000','--property=MemoryHigh=3500000000','--property=MemorySwapMax=0',
            '--property=CPUQuota='+str(count*100)+'%','--property=RuntimeMaxSec=1800',
            '--property=WorkingDirectory='+str(ROOT),'--property=StandardOutput=append:'+str(log),
            '--property=StandardError=append:'+str(log),'/usr/bin/taskset','-c',cpus,
            '/usr/bin/env','OPENBLAS_NUM_THREADS=1','OMP_NUM_THREADS=1','PYTHONUNBUFFERED=1',
            'FISSIONDB_ANCHOR_LIBRARY='+str(LIBRARY),'/usr/bin/python3',str(HERE/'run.py'),'run',
            '--name',name,'--replicas',str(replicas),'--clients',str(clients),'--cpus',cpus]
        subprocess.run(command,check=True)
        store('grid-state.json',dict(status='running',current=name,completed=len(completed),total=len(CASES),source_sha256=source_sha))
        while True:
            state=unit_state(unit)
            if state.get('MainPID')=='0' and state.get('SubState') in ('exited','failed','dead'):
                break
            time.sleep(2)
        store(name+'-unit-final.json',state)
        if state.get('Result')!='success' or state.get('ExecMainStatus')!='0' or not report.exists():
            store('grid-state.json',dict(status='failed',case=name,unit=state,completed=len(completed)))
            raise RuntimeError('Measured case failed; no automatic retry: '+name)
        data=json.loads(report.read_text())
        assert data['status']=='complete'
        completed.append(data)
    store('grid-report.json',dict(status='complete',cases=completed,source_sha256=source_sha))
    store('grid-state.json',dict(status='complete',completed=len(completed),total=len(CASES)))


if __name__=='__main__':main()
