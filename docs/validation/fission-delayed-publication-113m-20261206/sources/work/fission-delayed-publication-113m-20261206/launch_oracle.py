"""Run the read-only independent oracle after the measured service has exited."""
import argparse
import json
from pathlib import Path
import subprocess

from protocol_helpers import publish, sha

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def properties(unit):
    raw = subprocess.check_output(['systemctl', '--user', 'show', unit,
        '--property=MainPID,SubState,Result,ExecMainStatus,MemoryPeak,ControlGroup,InvocationID,'
        'ExecMainStartTimestamp,ExecMainExitTimestamp,MemoryMax,MemorySwapMax'], text=True)
    return dict(line.split('=', 1) for line in raw.splitlines() if '=' in line)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('run', choices=('pilot-a1', 'steady-a1'))
    parser.add_argument('--capture-final', action='store_true')
    args = parser.parse_args()
    run = HERE / 'runs' / args.run
    unit = 'fission-delayed113m-' + run.name + '-oracle-20261206-a1.service'
    if args.capture_final:
        launch = json.loads((run / 'oracle-launch.json').read_text())
        assert launch['unit'] == unit and sha(HERE / 'offline_oracle.py') == launch['oracle_sha256']
        observed = properties(unit)
        assert observed['MainPID'] == '0' and observed['SubState'] != 'running'
        publish(run / 'oracle-final-unit.json', {'unit': unit, 'properties': observed,
            'outside_measurements': True, 'launcher_sha256': sha(__file__)})
        print(json.dumps(observed))
        return
    measured = json.loads((run / 'launch.json').read_text())
    observed = properties(measured['unit'])
    assert observed['MainPID'] == '0' and observed['SubState'] == 'exited'
    assert observed['Result'] == 'success' and observed['ExecMainStatus'] == '0'
    assert (run / 'report.json').is_file() and (run / 'source-identities-after.json').is_file()
    assert not (run / 'oracle-launch.json').exists() and not (run / 'oracle-audit.json').exists()
    assert not (run / 'oracle-a1').exists()
    assert subprocess.check_output(['systemctl', '--user', 'show', unit,
        '--property=LoadState', '--value'], text=True).strip() == 'not-found'
    assert not subprocess.check_output(['systemctl', '--user', 'list-units', '--plain',
        '--no-legend', '--state=running', 'fission*'], text=True).strip()
    command = ['systemd-run', '--user', '--unit=' + unit, '--property=Type=exec',
        '--property=RemainAfterExit=yes', '--property=MemoryMax=4000000000',
        '--property=MemorySwapMax=0', '--property=AllowedCPUs=5', '--property=CPUAffinity=5',
        '--property=RuntimeMaxSec=3600', '--property=WorkingDirectory=' + str(ROOT),
        '--property=StandardOutput=append:' + str(run / 'oracle-worker.log'),
        '--property=StandardError=append:' + str(run / 'oracle-worker.log'),
        '--setenv=PYTHONPATH=' + str(ROOT / 'scripts'), '--setenv=OPENBLAS_NUM_THREADS=1',
        '--setenv=OMP_NUM_THREADS=1', '/usr/bin/python3', str(HERE / 'offline_oracle.py'),
        str(run), '--attempt', 'a1']
    publish(run / 'oracle-launch.json', {'unit': unit, 'command': command,
        'oracle_sha256': sha(HERE / 'offline_oracle.py'), 'launcher_sha256': sha(__file__),
        'measured_unit_before_oracle': observed, 'outside_measurements': True})
    result = subprocess.run(command, capture_output=True, text=True)
    publish(run / 'oracle-launch-result.json', {'returncode': result.returncode,
        'stdout': result.stdout, 'stderr': result.stderr, 'properties': properties(unit)})
    print(result.stdout + result.stderr, end='')
    result.check_returncode()


if __name__ == '__main__':
    main()
