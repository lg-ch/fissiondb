"""Pure timing and durable-pointer helpers for delayed publication experiments."""
import hashlib
import json
import math
import os
from pathlib import Path
import time


def sha(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        while data := stream.read(1024 * 1024):
            digest.update(data)
    return digest.hexdigest()


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish(path, value, *, replace=False):
    path = Path(path)
    temporary = path.with_name('.'+path.name+'.tmp')
    with temporary.open('x') as out:
        json.dump(value, out, sort_keys=True, indent=2, allow_nan=False)
        out.write('\n');out.flush();os.fsync(out.fileno())
    if replace:
        os.replace(temporary, path)
    else:
        os.link(temporary, path)
        temporary.unlink()
    sync_directory(path.parent)


def append(stream, value, *, durable=False):
    stream.write(json.dumps(value, sort_keys=True, allow_nan=False)+'\n')
    stream.flush()
    if durable:
        os.fsync(stream.fileno())


def offered_count(now_ns, t0_ns, rate, target):
    """Integer arithmetic keeps boundary records from floating-point drift."""
    return min(target, max(0, (now_ns-t0_ns)*rate//1_000_000_000))


def arrival_ns(row, t0_ns, rate):
    """Zero-based source row arrives when its one-based count is due."""
    return t0_ns + ((row+1)*1_000_000_000+rate-1)//rate


def backlog(now_ns, t0_ns, rate, target, acknowledged, visible):
    due = offered_count(now_ns, t0_ns, rate, target)
    assert 0 <= visible <= acknowledged <= target
    assert acknowledged <= due, 'ACK cannot precede offered source arrival'
    return {
        'time_ns':now_ns, 'offered':due, 'acknowledged':acknowledged, 'visible':visible,
        'not_acknowledged':due-acknowledged, 'not_visible':due-visible,
        'oldest_unacknowledged_age_seconds':max(0,(now_ns-arrival_ns(acknowledged,t0_ns,rate))/1e9) if due>acknowledged else 0,
        'oldest_not_visible_age_seconds':max(0,(now_ns-arrival_ns(visible,t0_ns,rate))/1e9) if due>visible else 0,
    }


def wait_until(deadline_ns, *, check=None):
    while True:
        remaining = (deadline_ns-time.monotonic_ns())/1e9
        if remaining <= 0:
            return
        if check is not None:
            check()
        time.sleep(min(.05, remaining))
