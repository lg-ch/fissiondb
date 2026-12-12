"""Read-only dependency gate: finish both existing 2GB services before 4GB work."""
import hashlib
import json
from pathlib import Path
import subprocess
import time

HERE=Path(__file__).resolve().parent
OLD=HERE.with_name('fission-frozen-graph-113m-20261206')


def sha(path):return hashlib.sha256(Path(path).read_bytes()).hexdigest()

def props(unit):
    raw=subprocess.check_output(['systemctl','--user','show',unit,
        '--property=MainPID,InvocationID,SubState,Result,ExecMainStatus'],text=True)
    return dict(row.split('=',1) for row in raw.splitlines() if '=' in row)


def check():
    services=[]
    for name in ('controller-launch.json','optional-diagnostic-controller-launch.json'):
        record=json.loads((OLD/name).read_text());state=props(record['unit'])
        if state['SubState']=='running' or state['MainPID']!='0':return None
        assert state['Result']=='success' and state['ExecMainStatus']=='0', (record['unit'],state)
        services.append({'unit':record['unit'],'properties':state,'launch_sha256':sha(OLD/name)})
    campaign=json.loads((OLD/'campaign.json').read_text())
    proofs=[]
    for run in campaign['runs']:
        for phase in ('initialize','ingestion','oracle','journal-audit'):
            path=OLD/'runs'/run['name']/f'final-{phase}-a1.json'
            proof=json.loads(path.read_text());assert proof['properties']['Result']=='success'
            proofs.append({'path':str(path),'sha256':sha(path)})
    for phase in ('recovery','ann-crud'):
        path=OLD/'runs/run3-graph'/f'final-{phase}-a1.json'
        proof=json.loads(path.read_text());assert proof['properties']['Result']=='success'
        proofs.append({'path':str(path),'sha256':sha(path)})
    decision=json.loads((OLD/'optional-diagnostic-decision.json').read_text())
    if decision['run_diagnostic']:
        done=json.loads((OLD/'optional-diagnostic-complete.json').read_text());assert done['status']=='complete'
        for phase in ('initialize','ingestion','journal-audit'):
            path=OLD/'isolated-write'/f'final-{phase}-a1.json'
            proof=json.loads(path.read_text());assert proof['properties']['Result']=='success'
            proofs.append({'path':str(path),'sha256':sha(path)})
    return {'status':'prior_2gb_campaign_and_optional_diagnostic_complete','services':services,
        'optional_diagnostic_decision':decision,'proofs':proofs}


def wait():
    while True:
        ready=check()
        if ready is not None:return ready
        time.sleep(5)
