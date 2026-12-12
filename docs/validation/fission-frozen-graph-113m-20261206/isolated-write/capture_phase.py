"""Capture successful terminal diagnostic service and require its output report."""
import argparse
import json
from pathlib import Path
import subprocess
from launch import HERE,PROPERTIES,publish

REPORTS={'initialize':'initialization.json','ingestion':'ingestion/report.json','journal-audit':'ingestion/journal-audit.json'}

def main():
    p=argparse.ArgumentParser();p.add_argument('phase',choices=REPORTS);a=p.parse_args()
    started=json.loads((HERE/f'started-{a.phase}-a1.json').read_text())
    raw=subprocess.check_output(['systemctl','--user','show',started['unit'],'--property='+PROPERTIES],text=True)
    state=dict(line.split('=',1) for line in raw.splitlines() if '=' in line)
    assert state['InvocationID']==started['properties']['InvocationID']
    assert state['MainPID']=='0' and state['SubState']!='running'
    assert state['Result']=='success' and state['ExecMainStatus']=='0',state
    report=json.loads((HERE/REPORTS[a.phase]).read_text());assert report['status'] in ('complete','pass')
    publish(HERE/f'final-{a.phase}-a1.json',{'unit':started['unit'],'properties':state,
        'terminal_memory_peak_not_used':'use in-process memory.peak recorded in phase report'})
    print(json.dumps(state),flush=True)

if __name__=='__main__':main()
