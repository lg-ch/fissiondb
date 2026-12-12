import hashlib,json,struct,sys
from pathlib import Path
from fissiondb.collection_backup import _rebind_files

root=Path(sys.argv[1]).resolve()
manifest=json.loads((root/'transfer-manifest.json').read_text())
def digest(path,start=0,length=None):
    h=hashlib.sha256()
    with path.open('rb') as f:
        f.seek(start)
        while length is None or length:
            data=f.read(8*1024**2 if length is None else min(length,8*1024**2))
            if not data:
                if length: raise RuntimeError('Truncated file')
                break
            h.update(data)
            if length is not None: length-=len(data)
    return h.hexdigest()
verified={}
for name,record in manifest['files'].items():
    p=root/name
    if p.stat().st_size!=record['size'] or digest(p)!=record['sha256']:
        raise RuntimeError('Copy verification failed: '+name)
    verified[name]=record['sha256']
    print('SHA256 verified',name,flush=True)
meta=root/'cascade256/meta.bin'
with meta.open('rb') as f: before=struct.unpack('<12Q',f.read(96))
payload=digest(meta,96,meta.stat().st_size-104)
_rebind_files(root,{'base':'base.f16bin','cascade':'cascade256','columns':{}})
with meta.open('rb') as f: after=struct.unpack('<12Q',f.read(96))
assert before[:10]==after[:10]
assert payload==digest(meta,96,meta.stat().st_size-104)
record={'source_files_verified':verified,'before_header':before,'after_header':after,
        'metadata_payload_sha256':payload,'metadata_after_sha256':digest(meta),
        'only_local_file_binding_and_metadata_checksum_changed':True}
(root/'verified-and-rebound.json').write_text(json.dumps(record,indent=2)+'\n')
