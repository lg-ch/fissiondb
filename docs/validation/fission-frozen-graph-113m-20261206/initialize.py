"""Create only a new private overlay and verify a private copy of base metadata."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import time
from fissiondb import AnchorIndex
from measure import CONFIG, WORK, limits, write


def identity(path):
    p=Path(path);s=p.stat()
    return {'path':str(p),'device':s.st_dev,'inode':s.st_ino,'bytes':s.st_size,
            'mtime_ns':s.st_mtime_ns,'ctime_ns':s.st_ctime_ns}


def immutable_paths():
    return [Path(CONFIG['base']),Path(CONFIG['metadata_source'])]+[
        Path(CONFIG['index'])/name for name in ('meta.txt','anchors.bin','offs.bin','scale.bin','blocks.bin')]+[
        Path(CONFIG['residual'])/name for name in ('residual.meta','res512.bin')]


def plain_open():
    return AnchorIndex(CONFIG['index'],CONFIG['base'],residual_dir=CONFIG['residual'],
        live_dir=CONFIG['live'],ordered_fields=CONFIG['ordered_fields'],
        fission_cell_capacity=CONFIG['cell_capacity'],fission_max_cells=CONFIG['max_cells'],auto_pack_bytes=0)


def main():
    limits();before=[identity(p) for p in immutable_paths()]
    live=Path(CONFIG['live'])
    assert not live.exists(), 'Refuse to replace an existing private overlay'
    live.parent.mkdir(parents=True,exist_ok=True)
    started=time.monotonic()
    with plain_open() as index:
        assert index.count==CONFIG['corpus_count'] and not index.deleted_count
        assert index.stats()['journal_bytes']==64
    creation_seconds=time.monotonic()-started
    source=Path(CONFIG['metadata_source']);target=live/'base-tags.bin'
    copying=time.monotonic()
    with source.open('rb') as src, target.open('xb') as dst:
        method='FICLONE private copy'
        try:fcntl.ioctl(dst.fileno(),0x40049409,src.fileno())
        except OSError:
            method='bounded 1MiB copy'
            while block:=src.read(1024*1024):dst.write(block)
        dst.flush();os.fsync(dst.fileno())
    digest=hashlib.sha256()
    with target.open('rb') as stream:
        while block:=stream.read(1024*1024):digest.update(block)
    assert digest.hexdigest()==CONFIG['metadata_sha256']
    assert target.stat().st_ino != source.stat().st_ino or target.stat().st_dev != source.stat().st_dev
    copy_seconds=time.monotonic()-copying
    with plain_open() as index:
        state=index.stats()
        assert index.count==CONFIG['corpus_count'] and not index.deleted_count
        assert state['journal_bytes']==64
    assert before==[identity(p) for p in immutable_paths()]
    write(WORK/'initialization.json',{'status':'complete','run':CONFIG['run_name'],
        'private_creation_seconds':creation_seconds,'metadata_copy_and_hash_seconds':copy_seconds,
        'metadata_copy_method':method,'metadata_sha256':digest.hexdigest(),'metadata_bytes':target.stat().st_size,
        'source_identities_before_and_after':before,'stats':state,'memory':limits()})

if __name__=='__main__':main()
