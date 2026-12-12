"""Capture the terminal service state, preserving intentional crash distinction."""
import argparse
import json
from pathlib import Path
from launch import HERE,props,publish

def main():
    p=argparse.ArgumentParser();p.add_argument('run');p.add_argument('phase');p.add_argument('--attempt',type=int,default=1)
    a=p.parse_args();run=HERE/'runs'/a.run
    started=json.loads((run/f'started-{a.phase}-a{a.attempt}.json').read_text())
    current=props(started['unit'])
    assert current['InvocationID']==started['properties']['InvocationID']
    assert current['SubState']!='running' and current['MainPID']=='0'
    expected_crash=a.phase=='mutations'
    if expected_crash:assert current['Result']=='signal' and current['ExecMainStatus']=='9'
    else:assert current['Result']=='success' and current['ExecMainStatus']=='0',current
    publish(run/f'final-{a.phase}-a{a.attempt}.json',{'unit':started['unit'],'properties':current,
        'intentional_sigkill':expected_crash,'terminal_memory_peak_not_used':'in-process cgroup memory.peak is authoritative'})
    print(json.dumps(current),flush=True)

if __name__=='__main__':main()
