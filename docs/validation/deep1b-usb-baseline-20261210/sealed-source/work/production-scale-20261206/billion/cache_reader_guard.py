#!/usr/bin/env python3
"""Read-only snapshot of readers and concurrent named campaign workers.

Input/output are small JSON records. Never reads command lines, environments,
file payloads or unrelated FD destinations. Identity matching uses device and
inode, so spaces, hard links and a '(deleted)' mapping suffix are unambiguous.
Inaccessible processes are disclosed, not treated as inspected. mincore=0 in
the evaluator independently proves that every served file starts nonresident.
"""
import json
import os
from pathlib import Path
import sys


def current_cgroup():
    return next(row.split(':', 2)[2] for row in Path('/proc/self/cgroup').read_text().splitlines() if row.startswith('0:'))


def inspect(request):
    paths = request['paths']
    if not isinstance(paths, list) or not 1 <= len(paths) <= 32 or not all(isinstance(p, str) and Path(p).is_absolute() for p in paths):
        raise ValueError('Require1..32 explicit absolute served-file paths')
    if type(request['parent_pid']) is not int or request['parent_pid'] <= 0:
        raise ValueError('Invalid calling process')
    group = current_cgroup()
    if group != request['parent_cgroup']:
        raise RuntimeError('Reader guard moved outside the measurement cgroup')
    targets = {}
    for value in paths:
        info = Path(value).stat()
        targets[(info.st_dev, info.st_ino)] = value
    readers, checked, uid_counts, inaccessible, campaign_jobs = [], 0, {}, [], []
    for process in Path('/proc').iterdir():
        if not process.name.isdecimal() or int(process.name) in (os.getpid(), request['parent_pid']):
            continue
        try:
            uid = process.stat().st_uid
            checked += 1
            uid_counts[str(uid)] = uid_counts.get(str(uid), 0) + 1
            try:
                comm = (process / 'comm').read_text().strip()[:64]
            except PermissionError:
                comm = None
            denied = []
            try:
                cg = next(row.split(':', 2)[2] for row in (process / 'cgroup').read_text().splitlines() if row.startswith('0:'))
                unit = next((part for part in reversed(cg.split('/')) if part.startswith('fission-') and part.endswith('.service')), None)
                engine = comm is not None and (comm.startswith('fissiondb-engin') or comm == 'fast-engine')
                if cg != group and (unit or engine):
                    campaign_jobs.append(dict(pid=int(process.name), uid=uid, comm=comm, unit=unit))
            except PermissionError:
                denied.append('cgroup')
            try:
                for row in (process / 'maps').read_text().splitlines():
                    fields = row.split(None, 5)
                    major, minor = (int(value, 16) for value in fields[3].split(':'))
                    key = (os.makedev(major, minor), int(fields[4]))
                    if key in targets:
                        readers.append(dict(pid=int(process.name), uid=uid, kind='mapping', target=targets[key]))
            except PermissionError:
                denied.append('maps')
            try:
                for descriptor in (process / 'fd').iterdir():
                    try:
                        info = descriptor.stat()
                    except FileNotFoundError:
                        continue
                    key = (info.st_dev, info.st_ino)
                    if key in targets:
                        readers.append(dict(pid=int(process.name), uid=uid, kind='open_fd', target=targets[key]))
            except PermissionError:
                denied.append('fd')
            if denied:
                inaccessible.append(dict(pid=int(process.name), uid=uid, comm=comm, denied=denied))
        except (FileNotFoundError, ProcessLookupError):
            continue
    return dict(status='complete' if not readers else 'readers_detected', uid=os.getuid(), checked_processes=checked,
                uid_counts=uid_counts, readers=readers, cgroup=group, inaccessible_processes=inaccessible,
                campaign_jobs=campaign_jobs,
                scope='Point-in-time inspection of accessible process mappings/FDs, plus all readable named Fission service cgroups and native engine names',
                limitation='Inaccessible mappings/FDs are not certified; no claim of global exclusion or continuous process inspection',
                paths=paths, payloads_read=False, command_lines_read=False, environments_read=False)


def main():
    raw = sys.stdin.buffer.read(65537)
    if len(raw) > 65536:
        raise ValueError('Guard request exceeds64KiB')
    print(json.dumps(inspect(json.loads(raw)), allow_nan=False))


if __name__ == '__main__':
    main()
