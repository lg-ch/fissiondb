"""Bounded preparation of private benchmark databases (Linux memory cgroups)."""
import os
from pathlib import Path
import sqlite3


def copy_database(source, destination):
    """SQLite-consistent backup with bounded dirty-file bursts.

    Without periodic writeback, a fast full-database backup can exhaust a tiny
    cgroup's dirty-page allowance before engine initialization, despite a small
    process RSS. Sync/drop destination cache every 16 MiB; never modify source.
    This preparation is excluded from timed ingestion/search phases.
    """
    destination = Path(destination)
    src = sqlite3.connect(Path(source).resolve().as_uri()+'?mode=ro', uri=True)
    dst = sqlite3.connect(destination)
    fd = None
    try:
        src.execute('PRAGMA cache_size=-1024')
        dst.execute('PRAGMA cache_size=-1024')
        page_size = src.execute('PRAGMA page_size').fetchone()[0]
        fd = os.open(destination, os.O_WRONLY)
        written = 0
        def progress(status, remaining, total):
            nonlocal written
            copied = (total-remaining)*page_size
            if copied-written >= 16*1024**2 or remaining == 0:
                os.fdatasync(fd)
                os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
                written = copied
        src.backup(dst, pages=128, progress=progress)
    finally:
        if fd is not None:
            os.close(fd)
        dst.close()
        src.close()
