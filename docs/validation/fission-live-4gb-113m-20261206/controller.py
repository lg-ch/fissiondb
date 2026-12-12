"""Resume only known unique services; preserve failed attempts without replay.

The 4GB comparison performs initialization and ingestion for all runs first, followed by each
independent journal + query oracle audit. Optional CRUD then targets run2-graph-mask.
No automatic retry of any failed phase or interrupted mutation is permitted.
"""
import argparse
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from launch import HERE,props

REPORTS={'initialize':'initialization.json','ingestion':'ingestion/report.json',
    'journal-audit':'ingestion/journal-audit.json','oracle':'ingestion/audit.json',
    'mutations':'mutations/crash-controller.json','recovery':'mutations/recovery/report.json',
    'ann-crud':'ann-crud/report.json'}


def run_command(*args,environment=None):
    subprocess.run([sys.executable,*map(str,args)],env=environment,check=True)


def phase(run_name,name):
    run=HERE/'runs'/run_name
    final=run/f'final-{name}-a1.json'
    if final.exists():
        assert (run/REPORTS[name]).exists(),f'Terminal phase lacks report: {run_name}/{name}'
        return
    started=run/f'started-{name}-a1.json'
    if not started.exists():
        assert not (run/f'launch-{name}-a1.json').exists(), 'Unknown launch outcome; inspect unit before recovery'
        run_command(HERE/'launch.py',run_name,name)
    record=json.loads(started.read_text());unit=record['unit']
    while True:
        state=props(unit)
        assert state['InvocationID']==record['properties']['InvocationID']
        if name=='mutations' and (run/'mutations/ready.json').exists() and state['SubState']=='running':
            env=dict(os.environ,FISSION_LIVE_4GB_RUN_DIR=str(run))
            assert not (run/'mutations/crash-controller.json').exists(), 'Interrupted crash controller needs explicit inspection'
            run_command(HERE/'crash_after_ack.py',environment=env)
            continue
        if state['SubState']!='running' and state['MainPID']=='0':break
        time.sleep(2)
    run_command(HERE/'capture_phase.py',run_name,name)
    assert (run/REPORTS[name]).exists(),f'Worker did not publish report: {run_name}/{name}'


def main():
    p=argparse.ArgumentParser();p.add_argument('--crud',action='store_true');a=p.parse_args()
    from prior_campaign import wait as wait_prior
    readiness=wait_prior()
    ready_file=HERE/'dependencies-ready.json'
    if not ready_file.exists():
        from launch import publish
        publish(ready_file,readiness)
    campaign=json.loads((HERE/'campaign.json').read_text())
    with (HERE/'controller.lock').open('a') as lock:
        fcntl.flock(lock.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        for row in campaign['runs']:
            phase(row['name'],'initialize');phase(row['name'],'ingestion')
        for row in campaign['runs']:
            phase(row['name'],'journal-audit');phase(row['name'],'oracle')
        if a.crud:
            for name in ('mutations','recovery','ann-crud'):phase('run2-graph-mask',name)
    print(json.dumps({'status':'all_requested_phases_complete','crud_included':a.crud}),flush=True)

if __name__=='__main__':main()
