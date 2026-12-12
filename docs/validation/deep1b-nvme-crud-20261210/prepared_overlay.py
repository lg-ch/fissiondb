"""Admission for the unused CRUD overlay linked before the ABBA freeze."""
import hashlib
from pathlib import Path


def require(value, message):
    if not value:
        raise ValueError(message)


def tag_identity(path):
    path = Path(path); value = path.stat()
    return dict(path=str(path), device=value.st_dev, inode=value.st_ino, size=value.st_size,
                mtime_ns=value.st_mtime_ns, ctime_ns=value.st_ctime_ns, nlink=value.st_nlink)


def check_prepared_overlay(preparation, output):
    output = Path(output).absolute(); live = output / 'live'
    require(output.is_dir() and not output.is_symlink() and live.is_dir() and not live.is_symlink(),
            'Prepared private overlay is missing or redirected')
    require(str(live) == preparation['live'] and {p.name for p in output.iterdir()} == {'live'},
            'Private attempt already used or serving path differs')
    tags = live / 'base-tags.bin'
    require(tags.is_file() and not tags.is_symlink() and
            tag_identity(tags) == preparation['shared_tags_identity'], 'Shared frozen tags changed')
    files = preparation['private_initial_files']
    require(set(files) >= {'live.log', 'ordered-fields.json'} and
            {p.name for p in live.iterdir()} == {'base-tags.bin'} | set(files), 'Prepared overlay contents differ')
    observed = {}
    for name, expected in files.items():
        require(Path(name).name == name, 'Unsafe initial overlay filename')
        path = live / name
        require(path.is_file() and not path.is_symlink() and path.stat().st_size <= 1024 * 1024,
                'Initial mutable overlay artifact is invalid or unexpectedly large')
        current = tag_identity(path)
        require(current == expected['identity'], 'Initial overlay identity changed: ' + name)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        require(digest == expected['sha256'], 'Initial overlay bytes changed: ' + name)
        observed[name] = dict(identity=current, sha256=digest)
    require((live / 'live.log').stat().st_size == 64, 'Prepared journal is not empty')
    return dict(status='unused_prepared_overlay', shared_tags_identity=tag_identity(tags),
                private_initial_files=observed, large_payload_copies=0, new_hardlinks=0)
