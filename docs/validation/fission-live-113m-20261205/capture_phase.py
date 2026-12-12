"""Capture final systemd state and verify the inputs recorded at phase launch."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import time

WORK = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('phase')
    parser.add_argument('--attempt', type=int, default=1)
    args = parser.parse_args()
    launch = json.loads((WORK/f'launch-{args.phase}-a{args.attempt}.json').read_text())
    started = json.loads((WORK/f'started-{args.phase}-a{args.attempt}.json').read_text())
    raw = subprocess.check_output(['systemctl', '--user', 'show', launch['unit'],
        '--property=MainPID,InvocationID,ActiveState,SubState,Result,ExecMainCode,ExecMainStatus,MemoryPeak,MemoryMax,MemorySwapMax,ControlGroup,ExecMainStartTimestamp,ExecMainExitTimestamp'], text=True)
    state = dict(line.split('=', 1) for line in raw.splitlines() if '=' in line)
    assert state['InvocationID'] == started['properties']['InvocationID']
    assert state['MainPID'] == '0', 'Phase still running'
    assert state['Result'] == 'success' and state['ExecMainStatus'] == '0', state
    verified = []
    for source in launch['sources']:
        digest = hashlib.sha256(Path(source['path']).read_bytes()).hexdigest()
        assert digest == source['sha256'], source['path']
        verified.append(source)
    cgroup = Path('/sys/fs/cgroup')/state['ControlGroup'].lstrip('/')
    resources = {name:(cgroup/name).read_text().strip() for name in
        ('memory.max','memory.peak','memory.swap.max','memory.swap.current','memory.events')} if state['ControlGroup'] and (cgroup/'memory.events').exists() else None
    if resources is None:
        result = {'status':'complete', 'checked_unix_ns':time.time_ns(), 'unit':launch['unit'],
                  'state':state, 'cgroup':None, 'cgroup_note':'Exited service cgroup removed; use in-process final report and systemd MemoryPeak.',
                  'launch_sources_unchanged':verified}
        destination = WORK/f'final-{args.phase}-a{args.attempt}.json'
        with destination.open('x') as out:
            json.dump(result,out,indent=2);out.write('\n')
        print(json.dumps({'phase':args.phase, 'status':result['status'], 'systemd_memory_peak':state['MemoryPeak']}))
        return
    events = dict((k,int(v)) for k,v in (line.split() for line in resources['memory.events'].splitlines()))
    assert all(events[key] == 0 for key in ('oom','oom_kill','oom_group_kill'))
    assert resources['memory.swap.current'] == resources['memory.swap.max'] == '0'
    result = {'status':'complete', 'checked_unix_ns':time.time_ns(), 'unit':launch['unit'],
              'state':state, 'cgroup':resources, 'launch_sources_unchanged':verified}
    destination = WORK/f'final-{args.phase}-a{args.attempt}.json'
    with destination.open('x') as out:
        json.dump(result,out,indent=2);out.write('\n')
    print(json.dumps({'phase':args.phase, 'status':result['status'], 'cgroup':resources}))


if __name__ == '__main__': main()
