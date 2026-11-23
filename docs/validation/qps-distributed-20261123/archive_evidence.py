#!/usr/bin/env python3
"""Archive QPS proofs and frozen code, excluding database/index payloads."""
from pathlib import Path
import hashlib
import json
import tarfile

REPO = Path(__file__).resolve().parents[3]
WORK = REPO/'work/qps-20261123'
OUT = Path(__file__).resolve().parent


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        while block := stream.read(1024*1024): h.update(block)
    return h.hexdigest()


def main():
    archive = OUT/'evidence.tar.gz'
    if archive.exists(): raise FileExistsError(archive)
    entries = {}
    for path in WORK.rglob('*'):
        if (not path.is_file() or '__pycache__' in path.parts or path.name.startswith('text.db')
                or path.suffix not in ('.json','.jsonl','.log','.py','.c','.h','.inc','.so')):
            continue
        entries['campaigns/'+str(path.relative_to(WORK))] = path
    references = {
        'live-final-0.jsonl': Path('/home/chatelet/fission-live-hybrid-1m-20261123-validation/final-0.jsonl'),
        'live-oracle.jsonl': Path('/home/chatelet/fission-live-hybrid-1m-20261123-validation/oracle.jsonl'),
        'static-cascade256-a.jsonl': Path('/home/chatelet/fission-cascade113m-20261117/results/final-cascade256-a.jsonl'),
    }
    for name,path in references.items(): entries['references/'+name] = path
    manifest = []
    for name,path in sorted(entries.items()):
        manifest.append(dict(name=name,size=path.stat().st_size,sha256=digest(path),source=str(path)))
    with tarfile.open(archive,'w:gz',compresslevel=6) as target:
        for row in manifest:
            path = entries[row['name']]
            info = target.gettarinfo(str(path),arcname=row['name'])
            info.uid = info.gid = 0; info.uname = info.gname = ''; info.mtime = 0
            with path.open('rb') as stream: target.addfile(info,stream)
    # Read the artifact back completely: verify all entry sizes and SHA256s.
    expected = {row['name']:row for row in manifest}
    with tarfile.open(archive,'r:gz') as source:
        for member in source:
            row = expected.pop(member.name)
            h = hashlib.sha256()
            with source.extractfile(member) as stream:
                while block := stream.read(1024*1024): h.update(block)
            if member.size != row['size'] or h.hexdigest() != row['sha256']:
                raise RuntimeError('Archive roundtrip mismatch: '+member.name)
    if expected: raise RuntimeError('Archive entries missing')
    result = dict(archive=archive.name,bytes=archive.stat().st_size,sha256=digest(archive),
                  entries=len(manifest),roundtrip_verified=True,files=manifest,
                  excluded='SQLite databases/WAL/SHM/locks, vector/index payloads, Python bytecode; original source references remain in frozen plans.')
    (OUT/'evidence-manifest.json').write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps({k:result[k] for k in ('bytes','sha256','entries','roundtrip_verified')}))


if __name__ == '__main__': main()
