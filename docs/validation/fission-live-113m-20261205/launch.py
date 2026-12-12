"""Launch one explicitly selected phase in a unique, bounded user service."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time

WORK = Path(__file__).resolve().parent
ROOT = WORK.parents[1]
CONFIG = json.loads((WORK/'config.json').read_text())
LIBRARY = WORK/'native/libfissiondb_anchor-base-tags.so'
PHASES = {'calibration':['measure.py','calibration'],'ingestion':['ingest.py'],
          'oracle':['live_oracle.py'],'mutations':['mutations.py','worker'],
          'recovery':['mutations.py','recovery'],'journal-audit':['audit_ingest_journal.py'],'ann-crud':['ann_crud.py']}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('phase',choices=PHASES)
    parser.add_argument('--attempt',type=int,default=1)
    args = parser.parse_args()
    assert args.attempt >= 1
    unit = f'fission-live113m-{args.phase}-20261205-a{args.attempt}.service'
    evidence = WORK/f'launch-{args.phase}-a{args.attempt}.json'
    assert not evidence.exists()
    state = subprocess.run(['systemctl','--user','show',unit,'--property=LoadState','--value'],capture_output=True,text=True)
    assert state.stdout.strip() == 'not-found', state.stdout
    assert LIBRARY.is_file()
    # Eviction is outside served timing and confined to this trial's input files.
    # All are read-only sources or a closed, fsynced private overlay.
    evicted = []
    paths = [Path(CONFIG['base']),Path(CONFIG['residual'])/'res512.bin']
    paths += [Path(CONFIG['index'])/name for name in ('anchors.bin','offs.bin','scale.bin')]
    paths += [p for p in Path(CONFIG['live']).iterdir() if p.is_file() and p.name not in ('live.lock',)]
    for path in paths:
        fd = os.open(path,os.O_RDONLY)
        try:
            started = time.monotonic()
            os.posix_fadvise(fd,0,0,os.POSIX_FADV_DONTNEED)
            evicted.append({'path':str(path),'seconds':time.monotonic()-started,'method':'POSIX_FADV_DONTNEED'})
        finally:
            os.close(fd)
    commands = PHASES[args.phase]
    program = WORK/commands[0]
    log = WORK/f'{args.phase}-a{args.attempt}.log'
    command = ['systemd-run','--user','--unit='+unit,
        '--property=Type=exec','--property=RemainAfterExit=yes',
        '--property=MemoryMax=2000000000','--property=MemorySwapMax=0',
        '--property=AllowedCPUs=5 6','--property=CPUAffinity=5 6','--property=RuntimeMaxSec=900',
        '--property=WorkingDirectory='+str(ROOT),
        '--property=StandardOutput=append:'+str(log),'--property=StandardError=append:'+str(log),
        '--setenv=PYTHONPATH='+str(ROOT/'scripts'),'--setenv=FISSIONDB_ANCHOR_LIBRARY='+str(LIBRARY),
        '--setenv=OPENBLAS_NUM_THREADS=1','--setenv=OMP_NUM_THREADS=1',
        '/usr/bin/python3',str(program),*commands[1:]]
    source_files = [LIBRARY,program,WORK/'measure.py',WORK/'config.json',WORK/'native_truth.py',WORK/'native_truth_norm.so',Path(CONFIG['truth'])]
    source_files += [WORK/name for name in ('mutations.py','mutation_audit.py','live_oracle.py','native_truth_norm.c')]
    source_files += [ROOT/name for name in ('scripts/fissiondb/anchors.py','scripts/fissiondb/_anchor_schema.py',
        'scripts/fissiondb/_anchor_ordered.py','src/anchor.c','src/anchor_live.c','src/anchor_live_base_tags.inc')]
    record = {'unit':unit,'phase':args.phase,'attempt':args.attempt,'command':command,'cache_preparation':evicted,
              'sources':[{'path':str(p),'sha256':hashlib.sha256(p.read_bytes()).hexdigest()} for p in source_files]}
    with evidence.open('x') as out: json.dump(record,out,indent=2);out.write('\n')
    completed = subprocess.run(command,capture_output=True,text=True)
    print(completed.stdout+completed.stderr,end='')
    if completed.returncode: raise RuntimeError(f'systemd-run failed: {completed.returncode}')
    props = subprocess.check_output(['systemctl','--user','show',unit,'--property=MainPID,InvocationID,ActiveState,SubState,Result,ExecMainStatus,MemoryMax,MemorySwapMax,AllowedCPUs,CPUAffinity'],text=True)
    with (WORK/f'started-{args.phase}-a{args.attempt}.json').open('x') as out:
        json.dump({'unit':unit,'properties':dict(line.split('=',1) for line in props.splitlines() if '=' in line)},out,indent=2)
        out.write('\n')
    print(props)


if __name__ == '__main__': main()
