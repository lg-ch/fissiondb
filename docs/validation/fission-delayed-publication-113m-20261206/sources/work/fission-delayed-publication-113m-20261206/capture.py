"""Read-only service/cgroup capture, including the final post-close peak."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess

from protocol_helpers import publish, sha

HERE = Path(__file__).resolve().parent
PROPERTIES = ('MainPID,InvocationID,ActiveState,SubState,Result,ExecMainCode,ExecMainStatus,'
              'ControlGroup,MemoryMax,MemorySwapMax,MemoryCurrent,MemoryPeak,MemorySwapCurrent,'
              'AllowedCPUs,CPUAffinity,ExecMainStartTimestamp,ExecMainExitTimestamp')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('run')
    parser.add_argument('--final', action='store_true')
    args = parser.parse_args()
    run = (HERE / 'runs' / args.run).resolve()
    assert run.parent == HERE / 'runs'
    launch = json.loads((run / 'launch.json').read_text())
    unit = launch['unit']
    raw = subprocess.check_output(['systemctl', '--user', 'show', unit,
                                   '--property=' + PROPERTIES], text=True)
    properties = dict(line.split('=', 1) for line in raw.splitlines() if '=' in line)
    terminal = properties['MainPID'] == '0' and properties['SubState'] != 'running'
    if args.final:
        assert terminal, 'Final capture requires all service processes to have exited'
    # systemd clears ControlGroup after reaping the service. Never substitute
    # the host root cgroup for an unavailable measured cgroup.
    membership = properties.get('ControlGroup', '')
    group = Path('/sys/fs/cgroup') / membership.lstrip('/') if membership and membership != '/' else None
    memory = {}
    missing = []
    for name in ('memory.max', 'memory.peak', 'memory.current', 'memory.swap.max', 'memory.swap.current'):
        path = group / name if group is not None else None
        if path is not None and path.exists():
            value = path.read_text().strip()
            memory[name] = int(value) if value != 'max' else value
        else:
            missing.append(name)
    for name in ('memory.events', 'memory.stat', 'cpu.stat', 'io.stat'):
        path = group / name if group is not None else None
        if path is not None and path.exists():
            value = path.read_text()
            memory[name] = (dict((key, int(number)) for key, number in
                                (line.split() for line in value.splitlines()))
                            if name != 'io.stat' else value)
        else:
            missing.append(name)
    pids = (group / 'cgroup.procs').read_text().split() if group is not None and (group / 'cgroup.procs').exists() else []
    processes = []
    for pid in pids:
        try:
            status = dict(line.split(':', 1) for line in (Path('/proc') / pid / 'status').read_text().splitlines())
            membership = (Path('/proc') / pid / 'cgroup').read_text().strip()
            processes.append({'pid': int(pid), 'cgroup': membership,
                **{name: status.get(name, '').strip() for name in
                   ('Name', 'PPid', 'VmRSS', 'VmHWM', 'Cpus_allowed_list')}})
        except FileNotFoundError:
            processes.append({'pid': int(pid), 'exited_during_capture': True})
    integrity = {}
    for key in ('runner_source_hashes', 'python_bindings', 'input_hashes'):
        integrity[key] = {path: Path(path).is_file() and sha(path) == expected
                          for path, expected in launch[key].items()}
    result = {'utc': datetime.now(timezone.utc).isoformat(), 'unit': unit,
              'properties': properties, 'terminal': terminal, 'memory': memory,
              'cgroup_available': group is not None and group.exists(),
              'capture_sha256': sha(__file__),
              'missing_cgroup_fields': missing, 'cgroup_pids': list(map(int, pids)),
              'processes': processes,
              'source_integrity': integrity, 'scope': 'Shared measured service, all children and page cache.'}
    if (run / 'progress.json').exists():
        result['progress'] = json.loads((run / 'progress.json').read_text())
    if args.final:
        destination = run / 'final-unit.json'
    else:
        directory = run / 'observations'
        directory.mkdir(exist_ok=True)
        destination = directory / (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ') + '.json')
    publish(destination, result)
    print(json.dumps({'proof': str(destination), 'unit': unit, 'terminal': terminal,
                      'state': properties['SubState'], 'result': properties['Result'],
                      'peak_bytes': memory.get('memory.peak'),
                      'current_bytes': memory.get('memory.current'),
                      'inserted': result.get('progress', {}).get('inserted'),
                      'integrity_pass': all(all(rows.values()) for rows in integrity.values())}))


if __name__ == '__main__':
    main()
