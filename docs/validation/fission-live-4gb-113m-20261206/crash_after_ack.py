"""Deliver one deliberate SIGKILL to this trial's ready mutation worker only."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time

WORK = Path(os.environ['FISSION_LIVE_4GB_RUN_DIR']).resolve()
UNIT = json.loads((WORK/'started-mutations-a1.json').read_text())['unit']


def properties():
    raw = subprocess.check_output(['systemctl','--user','show',UNIT,
        '--property=MainPID,InvocationID,ActiveState,SubState,Result,ExecMainCode,ExecMainStatus,ControlGroup'],text=True)
    return dict(line.split('=',1) for line in raw.splitlines() if '=' in line)


def main():
    output = WORK/'mutations/crash-controller.json'
    assert not output.exists(), 'Refuse to repeat a crash test'
    ready_path = WORK/'mutations/ready.json'
    ready = json.loads(ready_path.read_text())
    assert ready['status'] == 'ready_for_controller_sigkill' and ready['no_graceful_close'] is True
    before = properties()
    expected = json.loads((WORK/'started-mutations-a1.json').read_text())['properties']
    assert before['InvocationID'] == expected['InvocationID']
    assert before['SubState'] == 'running' and int(before['MainPID']) == ready['pid'] > 1
    ledger = WORK/'mutations/ledger.jsonl'
    assert hashlib.sha256(ledger.read_bytes()).hexdigest() == ready['ledger_sha256']
    cgroup = Path('/sys/fs/cgroup')/before['ControlGroup'].lstrip('/')
    resources = {name:(cgroup/name).read_text() for name in ('memory.max','memory.peak','memory.swap.max','memory.swap.current','memory.events')}
    events = dict((k,int(v)) for k,v in (line.split() for line in resources['memory.events'].splitlines()))
    assert all(events[key] == 0 for key in ('oom','oom_kill','oom_group_kill'))
    assert resources['memory.swap.max'].strip() == resources['memory.swap.current'].strip() == '0'
    record = {'unit':UNIT,'action':'deliberate SIGKILL after acknowledged mutations and fsynced external ledger',
              'ready_sha256':hashlib.sha256(ready_path.read_bytes()).hexdigest(),'before':before,
              'cgroup_before_signal':resources,'signal':9,'signal_requested_unix_ns':time.time_ns()}
    with output.open('x') as out:
        json.dump(record,out,indent=2);out.write('\n');out.flush()
    subprocess.run(['systemctl','--user','kill','--kill-whom=main','--signal=KILL',UNIT],check=True)
    deadline = time.monotonic()+15
    while True:
        after = properties()
        if after['MainPID'] == '0': break
        assert time.monotonic() < deadline,'Process did not exit after test signal'
        time.sleep(.1)
    assert after['InvocationID'] == before['InvocationID']
    assert after['ExecMainStatus'] == '9' and after['Result'] == 'signal'
    record['after'] = after
    record['status'] = 'deliberate_crash_confirmed'
    output.write_text(json.dumps(record,indent=2)+'\n')
    print(json.dumps(record,indent=2))


if __name__ == '__main__': main()
