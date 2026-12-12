"""Versioned launcher for the source-checkpoint publication trial; v1 remains sealed."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import time

from protocol_helpers import publish, sha

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
EXPECTED_HEAD = 'e807a4485a951f96b70bc35feb24b853b11c73de'
PROPERTIES = ('MainPID,InvocationID,ActiveState,SubState,Result,ExecMainCode,ExecMainStatus,'
              'ControlGroup,MemoryMax,MemorySwapMax,AllowedCPUs,CPUAffinity,'
              'ExecMainStartTimestamp,ExecMainExitTimestamp')


def props(unit):
    raw = subprocess.check_output(['systemctl', '--user', 'show', unit,
                                   '--property=' + PROPERTIES], text=True)
    return dict(line.split('=', 1) for line in raw.splitlines() if '=' in line)


def identity(path):
    stat = Path(path).stat()
    return dict(path=str(path), device=stat.st_dev, inode=stat.st_ino, bytes=stat.st_size,
                mtime_ns=stat.st_mtime_ns, ctime_ns=stat.st_ctime_ns)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('run')
    parser.add_argument('--check-only', action='store_true')
    args = parser.parse_args()
    run = (HERE / 'runs' / args.run).resolve()
    assert run.parent == HERE / 'runs'
    config = json.loads((run / 'config.json').read_text())
    prepared = json.loads((run / 'prepared-inputs.json').read_text())
    assert config['memory_max'] == 4_000_000_000 and config['shared_cgroup']
    assert config['run_name'] == run.name
    assert sha(run / 'config.json') == prepared['config_sha256']
    assert subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip() == EXPECTED_HEAD
    for path, digest in {**prepared['inputs'], **prepared['python_bindings']}.items():
        assert sha(path) == digest, 'Changed input: ' + path
    build_path = Path(config['native_build_evidence']['path'])
    build = json.loads(build_path.read_text())
    assert build['returncode'] == 0 and build['source_unchanged_during_build']
    assert build['library_sha256'] == sha(config['native_library']) == config['native_library_sha256']
    for item in build['files']:
        assert sha(build_path.parent / 'source' / item['path']) == item['sha256']
    runner_names = config['runner_source_names']
    entrypoint = config['runner_entrypoint']
    assert entrypoint == 'run_v2.py'
    assert entrypoint in runner_names and 'reader.py' in runner_names
    assert len(set(runner_names)) == len(runner_names)
    runner_hashes = {}
    for name in runner_names:
        path = (HERE / name).resolve()
        assert path.parent == HERE and path.suffix == '.py'
        runner_hashes[str(path)] = sha(path)
    assert shutil.disk_usage(ROOT).free >= config['min_free_disk_bytes'] + 20_000_000_000
    active = subprocess.check_output(['systemctl', '--user', 'list-units', '--plain',
                                     '--no-legend', '--state=running', 'fission*'], text=True)
    assert not active.strip(), 'Another Fission service is running: ' + active
    unit = 'fission-delayed113m-' + run.name + '-20261206.service'
    load = subprocess.check_output(['systemctl', '--user', 'show', unit,
                                   '--property=LoadState', '--value'], text=True).strip()
    assert load == 'not-found', 'Attempt unit already exists'
    assert not (run / 'launch.json').exists()
    if args.check_only:
        print(json.dumps({'status': 'ready', 'run': str(run), 'unit': unit,
                          'runner_files': len(runner_hashes), 'disk_free': shutil.disk_usage(ROOT).free}))
        return
    paths = [Path(config['base']), Path(config['metadata_source'])]
    paths += [Path(config['index']) / name for name in ('anchors.bin', 'offs.bin', 'scale.bin', 'blocks.bin')]
    paths += [Path(config['residual']) / 'res512.bin']
    evicted = []
    for path in paths:
        fd = os.open(path, os.O_RDONLY)
        try:
            start = time.monotonic()
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
            evicted.append({'path': str(path), 'seconds': time.monotonic() - start,
                            'method': 'POSIX_FADV_DONTNEED request, outside measurements'})
        finally:
            os.close(fd)
    command = ['systemd-run', '--user', '--unit=' + unit, '--property=Type=exec',
               '--property=RemainAfterExit=yes', '--property=MemoryMax=4000000000',
               '--property=MemorySwapMax=0', '--property=AllowedCPUs=5 6',
               '--property=CPUAffinity=5 6',
               '--property=RuntimeMaxSec=' + str(config['allowed_runtime_seconds']),
               '--property=WorkingDirectory=' + str(ROOT),
               '--property=StandardOutput=append:' + str(run / 'worker.log'),
               '--property=StandardError=append:' + str(run / 'worker.log'),
               '--setenv=PYTHONPATH=' + str(ROOT / 'scripts'),
               '--setenv=FISSIONDB_ANCHOR_LIBRARY=' + config['native_library'],
               '--setenv=FISSION_DELAYED_RUN_DIR=' + str(run),
               '--setenv=OPENBLAS_NUM_THREADS=1', '--setenv=OMP_NUM_THREADS=1',
               '--setenv=FISSIONDB_INGEST_THREADS=1', '--setenv=PYTHONHASHSEED=0',
               '/usr/bin/python3', str(HERE / entrypoint)]
    publish(run / 'launch.json', {'unit': unit, 'command': command, 'head': EXPECTED_HEAD,
        'config_sha256': sha(run / 'config.json'), 'runner_source_hashes': runner_hashes,
        'python_bindings': prepared['python_bindings'], 'input_hashes': prepared['inputs'],
        'cache_preparation': evicted, 'immutable_source_identities': list(map(identity, paths)),
        'launcher_sha256': sha(__file__), 'disk_free': shutil.disk_usage(ROOT).free,
        'shared_resource_scope': 'Writer, reader, loader and publication all inherit this one cgroup.'})
    result = subprocess.run(command, capture_output=True, text=True)
    publish(run / 'launch-result.json', {'returncode': result.returncode,
        'stdout': result.stdout, 'stderr': result.stderr, 'properties': props(unit)})
    print(result.stdout + result.stderr, end='')
    result.check_returncode()
    print(json.dumps(props(unit)))


if __name__ == '__main__':
    main()
