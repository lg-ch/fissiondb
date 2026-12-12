#!/usr/bin/env python3
"""Admit and explicitly launch the private functional CRUD1B attempt once."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
from prepared_overlay import check_prepared_overlay
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
COMPARISON = HERE.parent / 'nvme-filtering'
UNIT = 'fission-deep1b-nvme-crud-20261210-a2.service'


def require(value, message):
    if not value:
        raise ValueError(message)


def read(path):
    return json.loads(Path(path).read_text())


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def unit(name):
    result = subprocess.run(['systemctl', '--user', 'show', name, '-p', 'LoadState', '-p', 'SubState',
                             '-p', 'MainPID', '-p', 'Result', '-p', 'ExecMainStatus', '-p', 'InvocationID'],
                            capture_output=True, text=True)
    return dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)


def closed(name, invocation=None):
    current = unit(name)
    require(current.get('MainPID') == '0' and current.get('SubState') == 'exited' and
            current.get('Result') == 'success' and current.get('ExecMainStatus') == '0',
            'Prerequisite unit has not successfully exited: ' + name)
    if invocation is not None:
        require(current.get('InvocationID') == invocation, 'Prerequisite unit invocation changed')
    return current


def admit(protocol):
    for path, digest in protocol['fixed_helpers'].items():
        require(sha(path) == digest, 'Fixed helper changed: ' + path)
    for path, digest in protocol['source_sha256'].items():
        require(sha(path) == digest, 'Sealed CRUD source changed: ' + path)
    require(sha(protocol['candidate']) == protocol['candidate_sha256'], 'Candidate native library changed')
    require(protocol['candidate_sha256'] == '96a461c8b749d87157e63d96a4f79789a438195a95336062d251be3af124608a',
            'Unreviewed candidate library')
    audit = read(COMPARISON / 'campaign-a3/audit.json')
    state = read(COMPARISON / 'campaign-a3/state.json')
    require(state['status'] == 'complete' and state['audit_sha256'] == sha(COMPARISON / 'campaign-a3/audit.json') and
            audit['status'] == 'pass' and audit['count'] == 1_000_000_000 and audit['dimensions'] == 96 and
            audit['validation_measurements'] == 256 and audit['nprobe'] == 2048 and audit['rerank'] == 400 and
            audit['cross_pass_and_usb_ids_score_bits_candidates_filters_identical'] is True, 'ABBA qualification incomplete')
    terminal = {p['unit']: closed(p['unit'], p['invocation']) for p in audit['passes']}
    for name in ('fission-cold-archive-20261210-a2-no-reread.service', 'fission-storage-followup-20261210-a2-no-reread.service',
                 'fission-deep1b-nvme-migration-20261210-a2-no-reread.service',
                 'production-deep1b-nvme-prepare-20261210-a3.service',
                 'production-deep1b-nvme-campaign-20261210-a3.service'):
        terminal[name] = closed(name)
    sys.path.insert(0, str(COMPARISON))
    spec = importlib.util.spec_from_file_location('crud_nvme_contract', COMPARISON / 'common.py')
    common = importlib.util.module_from_spec(spec); spec.loader.exec_module(common)
    contract = read(COMPARISON / 'preparation-a3/contract.json')
    binding = read(COMPARISON / 'preparation-a3/binding.json')
    expected_proofs = {str(COMPARISON / 'preparation-a3' / name) for name in ('contract.json', 'binding.json')}
    require(set(audit['proof_sha256']) == expected_proofs, 'ABBA audit proof set differs')
    for path, digest in audit['proof_sha256'].items():
        require(sha(path) == digest, 'Current preparation differs from the audited ABBA contract: ' + path)
    common.verify_sources(contract); common.verify_binding(binding)
    preparation = read(protocol['preparation'])
    require(preparation['status'] == 'complete' and preparation['count'] == 1_000_000_000 and
            preparation['dimensions'] == 96, 'Wrong prepared corpus')
    expected_root = Path('/home/chatelet/fission-production-scale-20261210/deep1b')
    require(preparation['base'] == str(expected_root / 'base.f16bin') and
            preparation['index'] == str(expected_root / 'index') and
            preparation['residual'] == str(expected_root / 'residual') and
            preparation['live'] == str(expected_root / 'crud-a2/live'), 'Unexpected serving paths')
    require(protocol['output'] == str(expected_root / 'crud-a2'), 'Unexpected private output path')
    helper = common.helpers()
    paths = helper.served_files(preparation)
    require(all(p.is_file() and not p.is_symlink() and p.stat().st_dev == 66306 for p in paths),
            'Every served payload must be a regular NVMe file')
    guard = helper.reader_guard(paths)
    available = os.statvfs(expected_root)
    available_bytes = available.f_bavail * available.f_frsize
    require(available_bytes >= protocol['reserve_bytes'] + 16_777_216,
            'Private mutation headroom would violate available-space reserve')
    prepared = check_prepared_overlay(preparation, protocol['output'])
    require(unit(UNIT).get('LoadState') == 'not-found', 'CRUD unit already exists; preserve and inspect prior attempt')
    return preparation, dict(status='admitted', time_ns=time.time_ns(), prerequisites=terminal,
                             readers=guard, available_bytes=available_bytes, prepared_overlay=prepared,
                             protocol_sha256=sha(HERE / 'protocol-a2.json'),
                             comparison_audit_sha256=sha(COMPARISON / 'campaign-a3/audit.json'),
                             preparation_sha256=sha(protocol['preparation']),
                             binding_sha256=sha(COMPARISON / 'preparation-a3/binding.json'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--check', action='store_true')
    mode.add_argument('--apply', action='store_true')
    parser.add_argument('--protocol-sha256')
    args = parser.parse_args()
    protocol = read(HERE / 'protocol-a2.json')
    if args.apply:
        require(args.protocol_sha256 == sha(HERE / 'protocol-a2.json'), 'Reviewed protocol SHA is required')
    preparation, admission = admit(protocol)
    control = HERE / 'run-a2'
    require(not control.exists(), 'Control output already exists; no blind retry')
    command = ['systemd-run', '--user', '--unit=' + UNIT, '--property=RemainAfterExit=yes',
               '--property=MemoryMax=4000000000', '--property=MemorySwapMax=0', '--property=CPUQuota=100%',
               '--property=WorkingDirectory=' + str(ROOT), '--property=StandardOutput=append:' + str(control / 'worker.log'),
               '--property=StandardError=append:' + str(control / 'worker.log'), '--setenv=OMP_NUM_THREADS=1',
               '--setenv=OPENBLAS_NUM_THREADS=1', '--setenv=FISSIONDB_INGEST_THREADS=1', '--setenv=PYTHONUNBUFFERED=1',
               '/usr/bin/taskset', '-c', '5', '/usr/bin/python3', str(HERE / 'crud_a2.py'),
               '--base', preparation['base'], '--index', preparation['index'], '--residual', preparation['residual'],
               '--source-live', preparation['live'], '--preparation', protocol['preparation'],
               '--library', protocol['candidate'], '--output', protocol['output'], '--nprobe', '2048', '--rerank', '400',
               '--bulk-count', '160', '--memory-max', '4000000000', '--reserve-bytes', '50000000000',
               '--control-output', str(control)]
    if args.check:
        print(json.dumps(dict(admission=admission, command=command))); return
    control.mkdir()
    fd=os.open(HERE,os.O_RDONLY|os.O_DIRECTORY)
    try:os.fsync(fd)
    finally:os.close(fd)
    from prepare import atomic
    atomic(control / 'admission.json', admission)
    atomic(control / 'command.json', command)
    result = subprocess.run(command, capture_output=True, text=True)
    actual = unit(UNIT)
    atomic(control / 'launch.json', dict(returncode=result.returncode, stdout=result.stdout, stderr=result.stderr,
                                       unit=actual, time_ns=time.time_ns()))
    require(result.returncode == 0 and actual.get('InvocationID'), 'Launch failed; inspect preserved launch evidence')
    print(json.dumps(dict(unit=UNIT, invocation=actual['InvocationID'], control=str(control))))


if __name__ == '__main__':
    main()
