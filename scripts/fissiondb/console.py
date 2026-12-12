"""Local administration console backed by the native FissionDB engine.

Run: fissiondb-console --root /path/to/collections --port 8090
Index registration does not open/replay the journal. Load is an explicit job.
"""
from __future__ import annotations
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import asdict,dataclass,field,is_dataclass
import fcntl
import fnmatch
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import re
import signal
import shutil
import stat
import struct
import threading
import time
from urllib.parse import urlsplit,parse_qs,unquote
import uuid
import numpy as np

WEB=Path(__file__).with_name('web')
FISSION_MAGIC=0x314e4f4953534946


def decode_json(raw):
    """Keep Python int64 precision; reject ambiguous duplicate members."""
    def unique(pairs):
        result={}
        for key,value in pairs:
            if key in result:raise ValueError('Repeated JSON member: '+key)
            result[key]=value
        return result
    return json.loads(raw,object_pairs_hook=unique,
        parse_constant=lambda v:(_ for _ in ()).throw(ValueError('Nonfinite JSON')))


def decode_text_fields(body):
    # Browsers send editor contents verbatim instead of passing exact integers
    # through JavaScript Number. The structured API remains available too.
    for target in ('document','parameters','where','vector','metadata'):
        raw=target+'_json'
        if raw in body:
            if target in body:raise ValueError('Use only '+target+' or '+raw)
            if not isinstance(body[raw],str):raise ValueError(raw+' must be a JSON string')
            body[target]=decode_json(body.pop(raw))
    return body


def disk_usage(path, seen=None):
    """Count logical and allocated bytes without following directory symlinks."""
    seen=set() if seen is None else seen
    buckets={k:0 for k in ('codes','journal','vectors','routing','sqlite','other')};allocated=0;files=0
    for directory,dirs,names in os.walk(path,followlinks=False):
        dirs[:]=[d for d in dirs if not (Path(directory)/d).is_symlink()]
        for name in names:
            p=Path(directory)/name
            if p.is_symlink():continue
            try:s=p.stat()
            except FileNotFoundError:continue
            identity=(s.st_dev,s.st_ino)
            if identity in seen:continue
            seen.add(identity)
            kind='other'
            if name=='fission.codes' or name.startswith('res512') or name in ('blocks.bin','prefix.bin','suffix.bin'):kind='codes'
            elif name=='live.log':kind='journal'
            elif name in ('live.rows','base.f16bin'):kind='vectors'
            elif name in ('fission.state','anchors.bin','scale.bin','offs.bin'):kind='routing'
            elif name.startswith('text.db'):kind='sqlite'
            buckets[kind]+=s.st_size;allocated+=s.st_blocks*512;files+=1
    return dict(logical_bytes=sum(buckets.values()),allocated_bytes=allocated,files=files,breakdown=buckets)


def offline_snapshot(path):
    if (path/'collection.json').is_file():
        from .mapping import IndexMapping
        mapping=IndexMapping.load(path/'mapping.json')
        return dict(dim=mapping.dimensions,documents=None,cells=None,source='collection_manifest',counts=None,slots=None)
    meta=(path/'meta.txt').read_text().split()
    if len(meta)<6:raise ValueError('Invalid collection header')
    result=dict(dim=int(meta[8] if len(meta)>8 else meta[1]),documents=int(meta[5]),cells=int(meta[0]),source='disk_snapshot',counts=None,slots=None)
    state=path/'live/fission.state'
    if state.exists():
        with state.open('rb') as f:
            raw=f.read(128)
            if len(raw)!=128:raise ValueError('Truncated fission header')
            h=struct.unpack('<16Q',raw)
            if h[0]!=FISSION_MAGIC or h[1] not in (1,2) or h[11]>1_000_000:raise ValueError('Unsupported fission snapshot')
            raw=f.read(h[11]*12)
            if len(raw)!=h[11]*12:raise ValueError('Truncated cell directory')
            cells=np.frombuffer(raw,dtype='<u4').reshape(-1,3)
            rowfile=path/'live/live.rows'
            rowbytes=h[8]*4
            rowcount=rowfile.stat().st_size if rowfile.is_file() else None
            documents=result['documents']+rowcount//rowbytes if rowcount is not None and rowbytes and rowcount%rowbytes==0 else None
            result.update(documents=documents,vector_records=int(h[15]),cells=int(h[11]),capacity=int(h[9]),
                          counts=cells[:,2].copy(),slots=np.where(cells[:,0]==2**32-1,0,(cells[:,1].astype('u8')-cells[:,0]+1)*512).astype('u4') if h[1]==2 else None,
                          updated_at=state.stat().st_mtime)
    return result


def distribution(counts,slots,capacity=None,offset=0,limit=30,sort='size_desc'):
    if counts is None:return None
    counts=np.asarray(counts);known_slots=slots is not None
    slots=np.asarray(slots) if known_slots else np.zeros(len(counts),dtype='u4');n=len(counts)
    maximum=int(counts.max()) if n else 0
    bins=20
    edges=np.linspace(0,max(1,maximum),bins+1)
    hist,_=np.histogram(counts,bins=edges)
    if sort not in ('size_desc','size_asc','id'):raise ValueError('Invalid cell sort')
    order=np.arange(n) if sort=='id' else np.argsort(counts,kind='stable')
    if sort=='size_desc':order=order[::-1]
    selected=order[offset:offset+limit]
    return dict(total=n,entries=int(counts.sum()),mean=float(counts.mean()) if n else 0,
                p50=float(np.percentile(counts,50)) if n else 0,p95=float(np.percentile(counts,95)) if n else 0,maximum=maximum,
                used_bytes=int(counts.sum())*84,reserved_bytes=int(slots.sum())*84 if known_slots else None,
                capacity=capacity,bins=[dict(start=float(edges[i]),end=float(edges[i+1]),count=int(hist[i])) for i in range(bins)],
                offset=offset,limit=limit,rows=[dict(id=int(i),entries=int(counts[i]),slots=int(slots[i]) if known_slots else None,bytes=int(counts[i])*84) for i in selected])


@dataclass
class Entry:
    id:str
    name:str
    path:Path
    state:str='unloaded'
    error:str|None=None
    index:object=None
    guard:threading.RLock=field(default_factory=threading.RLock)
    disk:dict|None=None
    disk_at:float=0
    snapshot:dict|None=None
    mapping:object=None


class Catalog:
    def __init__(self,roots,state,*,index_factory=None,query_executor=None,max_searches=2,search_workers=1,search_contexts=64):
        if type(max_searches) is not int or not 1<=max_searches<=16:
            raise ValueError('max_searches must be in [1,16]')
        if type(search_workers) is not int or not 1<=search_workers<=16:raise ValueError('search_workers must be in [1,16]')
        if type(search_contexts) is not int or not 1<=search_contexts<=256:raise ValueError('search_contexts must be in [1,256]')
        self.search_workers=search_workers;self.search_contexts=search_contexts
        self.roots=[Path(r).resolve() for r in roots]
        if not self.roots:raise ValueError('At least one collection root is required')
        self.state_path=Path(state);self.entries={};self.jobs={};self.lock=threading.RLock()
        self.index_factory=index_factory;self.query_executor=query_executor
        self.search_slots=threading.BoundedSemaphore(max_searches)
        self.max_searches=max_searches;self.delete_plans={}
        self.group_lock=threading.RLock();self.anchor_group=None;self.anchor_signature=None
        self.document_cursor_secret=os.urandom(32)
        self.pool=ThreadPoolExecutor(max_workers=2,thread_name_prefix='fission-admin')
        self.closing=False;self.started=time.time()
        if self.state_path.exists():
            for row in json.loads(self.state_path.read_text()).get('indexes',[]):
                path=self.allowed(row['path'])
                self.entries[row['id']]=Entry(row['id'],row['name'],path)

    def _mapping(self,e):
        from .mapping import IndexMapping
        path=e.path/'mapping.json'
        return IndexMapping.load(path) if path.exists() else e.mapping

    def resolve(self,pattern='*',*,maximum=64):
        from .mapping import validate_index_pattern
        pattern=validate_index_pattern(pattern)
        with self.lock:
            rows=tuple(sorted((e for e in self.entries.values()
                               if fnmatch.fnmatchcase(e.name,pattern)),key=lambda e:(e.name,e.id)))
        if len(rows)>maximum:raise ValueError(f'Pattern selects more than {maximum} indexes; narrow it')
        return rows

    def inventory(self,pattern='*'):
        entries=self.resolve(pattern,maximum=10000);rows=[];seen=set()
        logical=allocated=0
        for e in entries:
            try:
                rows.append(self.describe(e))
                usage=disk_usage(e.path,seen)
                logical+=usage['logical_bytes'];allocated+=usage['allocated_bytes']
            except (OSError,ValueError) as exc:
                rows.append(dict(id=e.id,name=e.name,path=str(e.path),state='error',error=str(exc),disk=None,ram={'tracked_bytes':None}))
        with self.lock:jobs=[dict(j) for j in self.jobs.values()];catalog_count=len(self.entries)
        rss=int(Path('/proc/self/status').read_text().split('VmRSS:')[1].split()[0])*1024
        known=[r['ram']['tracked_bytes'] for r in rows if r['ram']['tracked_bytes'] is not None]
        return dict(indexes=rows,jobs=jobs,roots=list(map(str,self.roots)),pattern=pattern,catalog_count=catalog_count,
            totals=dict(indexes=len(rows),loaded=sum(r['state']=='loaded' for r in rows),
                        tracked_bytes=sum(known),tracked_indexes=len(known),
                        logical_bytes=logical,allocated_bytes=allocated,
                        disk_scope='Distinct local regular-file inodes; symlinks excluded',
                        ram_scope='Native allocations only; process RSS reported separately'),
            process=dict(rss_bytes=rss,pid=os.getpid(),uptime_seconds=time.time()-self.started,max_searches=self.max_searches))

    def mappings(self,pattern='*'):
        from .console_discover import mappings
        return mappings(self,pattern)

    def discover_query(self,request):
        from .console_discover import documents
        return documents(self,request,decode_json)

    def _idle(self,e):
        if e.index or e.state not in ('unloaded','error') or any(
                j['index_id']==e.id and j['state'] in ('queued','running') for j in self.jobs.values()):
            raise ValueError('Unload every selected index and wait for pending jobs first')

    def _delete_identity(self,e):
        path=e.path
        if path in self.roots or self.state_path==path or self.state_path.is_relative_to(path):
            raise ValueError('Cannot delete a collection root or the console catalog')
        self.allowed(path)
        # Refuse replacement by a symlink, including an ancestor under a root.
        if path.resolve()!=path or path.is_symlink():raise ValueError('Deletion refuses symlink paths')
        s=path.lstat()
        if not stat.S_ISDIR(s.st_mode):raise ValueError('Collection directory is unavailable')
        for other in self.entries.values():
            if other.id!=e.id and (other.path.is_relative_to(path) or path.is_relative_to(other.path)):
                raise ValueError('Overlapping collection directories cannot be deleted')
        return (s.st_dev,s.st_ino,s.st_mtime_ns)

    def preview_delete(self,pattern):
        entries=self.resolve(pattern)
        if not entries:raise ValueError('Pattern matches no indexes')
        with ExitStack() as stack:
            for e in sorted(entries,key=lambda e:e.id):stack.enter_context(e.guard)
            with self.lock:
                for e in entries:self._idle(e)
                identities={e.id:self._delete_identity(e) for e in entries}
                now=time.monotonic()
                self.delete_plans={k:v for k,v in self.delete_plans.items() if v['expires']>now}
                if len(self.delete_plans)>=16:raise ValueError('Too many pending deletion previews')
                token=uuid.uuid4().hex
                self.delete_plans[token]=dict(expires=now+300,entries=entries,identities=identities)
                seen=set();rows=[]
                for e in entries:rows.append(dict(id=e.id,name=e.name,path=str(e.path),disk=disk_usage(e.path,seen)))
        return dict(token=token,expires_in_seconds=300,indexes=rows,
                    allocated_bytes=sum(r['disk']['allocated_bytes'] for r in rows),
                    confirmation='DELETE',files_deleted=False)

    def confirm_delete(self,token,confirmation):
        if confirmation!='DELETE':raise ValueError('Explicit DELETE confirmation is required')
        with self.lock:
            plan=self.delete_plans.pop(token,None)
        if plan is None or plan['expires']<=time.monotonic():raise ValueError('Deletion preview expired or already used')
        entries=plan['entries']
        with ExitStack() as stack:
            for e in sorted(entries,key=lambda e:e.id):stack.enter_context(e.guard)
            with self.lock:
                # Validate the whole frozen selection before deleting anything.
                for e in entries:
                    if self.entries.get(e.id) is not e:raise ValueError('Selection changed; preview again')
                    self._idle(e)
                    if self._delete_identity(e)!=plan['identities'][e.id]:raise ValueError('Directory changed; preview again')
                    locks=([e.path/'collection.lock',e.path/'text.db.live.lock'] if (e.path/'collection.json').is_file()
                           else [e.path/'live/live.lock'])
                    for lock in locks:
                        if not lock.is_file() or lock.is_symlink():raise ValueError('Collection writer lock is unavailable')
                        fd=os.open(lock,os.O_RDWR|os.O_NOFOLLOW);stack.callback(os.close,fd)
                        try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                        except BlockingIOError:raise ValueError('A selected index is open in another process') from None
                if not shutil.rmtree.avoids_symlink_attacks:raise RuntimeError('Safe directory deletion is unavailable on this platform')
                deleted=[]
                try:
                    for e in entries:
                        # Rename through a fixed parent FD, then verify that
                        # the directory being deleted is the previewed inode.
                        # A concurrent path replacement cannot expand selection.
                        parent=os.open(e.path.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
                        try:
                            quarantine='.fission-delete-'+uuid.uuid4().hex
                            os.rename(e.path.name,quarantine,src_dir_fd=parent,dst_dir_fd=parent)
                            moved=os.stat(quarantine,dir_fd=parent,follow_symlinks=False)
                            if (moved.st_dev,moved.st_ino)!=plan['identities'][e.id][:2]:
                                try:os.stat(e.path.name,dir_fd=parent,follow_symlinks=False)
                                except FileNotFoundError:
                                    os.rename(quarantine,e.path.name,src_dir_fd=parent,dst_dir_fd=parent)
                                raise OSError('Directory changed during deletion; no replacement was deleted')
                            os.fsync(parent)
                            shutil.rmtree(quarantine,dir_fd=parent)
                            os.fsync(parent)
                        finally:os.close(parent)
                        self.entries.pop(e.id);deleted.append(e.id)
                        self.save()
                except OSError as exc:
                    raise OSError(f'Deletion interrupted after {len(deleted)} indexes; refresh inventory: {exc}') from exc
        return dict(deleted=deleted,files_deleted=True)

    def search(self,request):
        if not isinstance(request,dict):raise ValueError('Expected a search object')
        if set(request)-{'pattern','mode','vector','text','where','top_k','nprobe','rerank'}:
            raise ValueError('Unknown search option')
        from .query import SearchQuery
        parsed=SearchQuery.from_dict(dict(index_pattern=request.get('pattern','*'),mode=request.get('mode','vector'),
            **{k:v for k,v in request.items() if k in ('vector','text','where','top_k')}))
        entries=self.resolve(request.get('pattern','*'))
        if not entries:raise ValueError('Pattern matches no indexes')
        if len({e.name for e in entries})!=len(entries):
            raise ValueError('Selected indexes have duplicate names; rename them before a pattern search')
        mode=str(request.get('mode','vector')).lower()
        if mode not in ('vector','text','hybrid'):raise ValueError('Unsupported search mode')
        mappings=[self._mapping(e) for e in entries]
        if len(entries)>1 and any(m is None for m in mappings):
            raise ValueError('Multi-index search needs a persisted model/dimension mapping on every index')
        known=[m for m in mappings if m is not None]
        for mapping in known[1:]:known[0].assert_compatible(mapping,mode=mode,fields=tuple((request.get('where') or {}).keys()))
        for m in mappings:
            if m is not None:
                parsed.validated(m)
        if not self.search_slots.acquire(False):raise BlockingIOError('Search capacity exhausted; retry later')
        try:
            if self.query_executor is not None:return self.query_executor(entries,request)
            if all((e.path/'collection.json').is_file() for e in entries):
                if 'nprobe' in request or 'rerank' in request:
                    raise ValueError('Mapped collection budgets are configured when opening the collection')
                if len(entries)>1:
                    from .multi_search import search_collections
                    # Keep unload/close out of this whole operation. Entry and
                    # snapshot locks always use a canonical acquisition order.
                    with ExitStack() as stack:
                        for e in sorted(entries,key=lambda entry:entry.id):
                            stack.enter_context(e.guard)
                            if not e.index or e.state!='loaded':
                                raise ValueError('Load every selected index before searching')
                        result=search_collections({e.name:e.index for e in entries},parsed)
                    names={e.name:e.id for e in entries}
                    for hit in result['hits']:hit['index_id']=names[hit['index']]
                    result.update(indexes=[e.id for e in entries],mode=mode,
                                  wall_ms=result['stats']['total_ms'])
                    return result
                began=time.perf_counter();hits=[];stats=[]
                for e in entries:
                    with e.guard:
                        if not e.index or e.state!='loaded':raise ValueError('Load every selected index before searching')
                        ids,scores,detail=e.index.search(vector=request.get('vector'),text=request.get('text'),
                            mode=mode,where=request.get('where'),top_k=request.get('top_k',10))
                    hits.extend(dict(index=e.name,index_id=e.id,id=int(i),score=float(s)) for i,s in zip(ids,scores))
                    stats.append(dict(index_id=e.id,stats=detail))
                hits.sort(key=lambda h:(-h['score'],h['index_id'],h['id']))
                return dict(hits=hits[:request.get('top_k',10)],indexes=[e.id for e in entries],stats=stats,
                    wall_ms=(time.perf_counter()-began)*1000,mode=mode)
            if mode!='vector':raise ValueError('This console backend supports vector search only; configure the text/hybrid runtime')
            if any((e.path/'collection.json').is_file() for e in entries):
                raise ValueError('Convert legacy indexes before mixing collection engines in one search')
            with self.group_lock:
                if self.closing:raise ValueError('Console is stopping')
                with self.lock:available=list(self.entries.values())
                loaded=[e for e in available if e.index is not None and
                        e.state=='loaded' and not (e.path/'collection.json').is_file()]
                if any(e not in loaded for e in entries):
                    raise ValueError('Load every selected index before searching')
                if len({e.name for e in loaded})!=len(loaded):raise ValueError('Rename duplicate loaded index names before searching')
                signature=tuple(sorted((e.id,e.name,id(e.index)) for e in loaded))
                if self.anchor_signature!=signature:
                    self._close_anchor_group()
                    from .anchor_group import AnchorSearchGroup
                    self.anchor_group=AnchorSearchGroup({e.name:e.index for e in loaded},
                        mappings={e.name:self._mapping(e) for e in loaded},
                        workers=self.search_workers,max_requests=self.max_searches,max_contexts=min(self.search_contexts,len(loaded)*self.search_workers))
                    self.anchor_signature=signature
                group=self.anchor_group
                names={e.name:e.id for e in loaded}
            # Unload may start here. The group's admission gate either retains
            # all indexes until completion or rejects this request explicitly.
            result=group.search(request['vector'],pattern=request.get('pattern','*'),
                where=request.get('where') if known else anchor_where(entries[0],request.get('where')),top_k=request.get('top_k',10),
                nprobe=request.get('nprobe'),rerank=request.get('rerank',400))
            for hit in result['hits']:hit['index_id']=names[hit['index']]
            result.update(indexes=[names[name] for name in result['indexes']],mode=mode)
            return result
        finally:self.search_slots.release()

    def _close_anchor_group(self):
        # Caller holds group_lock. close() drains admitted requests before any
        # underlying index can be unloaded, packed or flushed.
        if self.anchor_group is not None:self.anchor_group.close()
        self.anchor_group=None;self.anchor_signature=None

    def allowed(self,path):
        path=Path(path).expanduser().resolve()
        if not any(path==r or path.is_relative_to(r) for r in self.roots):raise ValueError('Path is outside the configured collection roots')
        return path

    def save(self):
        self.state_path.parent.mkdir(parents=True,exist_ok=True)
        tmp=self.state_path.with_suffix('.tmp')
        tmp.write_text(json.dumps({'indexes':[dict(id=e.id,name=e.name,path=str(e.path)) for e in self.entries.values()]},indent=2));tmp.replace(self.state_path)

    def register(self,path,name=None):
        path=self.allowed(path)
        if not (path/'collection.json').is_file() and (not (path/'meta.txt').is_file() or not (path/'anchors.bin').is_file()):
            raise ValueError('Collection manifest or legacy index header is required')
        name=str(name or path.name).strip()
        if not 1<=len(name)<=100:raise ValueError('Name must contain 1..100 characters')
        with self.lock:
            for e in self.entries.values():
                if e.path==path:return e
            key=hashlib.sha256(str(path).encode()).hexdigest()[:16]
            e=Entry(key,name,path);self.entries[key]=e;self.save();return e

    def discover(self):
        found=[]
        for root in self.roots:
            if not root.is_dir():continue
            for directory,dirs,names in os.walk(root,followlinks=False):
                depth=len(Path(directory).relative_to(root).parts)
                dirs[:]=[d for d in dirs if not d.startswith('.') and d not in ('node_modules','venv') and not (Path(directory)/d).is_symlink()] if depth<4 else []
                if 'collection.json' in names or ('meta.txt' in names and 'anchors.bin' in names):
                    try:found.append(self.register(directory).id)
                    except (ValueError,OSError):pass
                    dirs[:]=[]
                if len(found)>=100:return found
        return found

    def get(self,key):
        with self.lock:
            if key not in self.entries:raise KeyError('Unknown index')
            return self.entries[key]

    def describe(self,e,details=False,**paging):
        with e.guard:
            if e.disk is None or time.monotonic()-e.disk_at>15:
                e.disk=disk_usage(e.path);e.disk_at=time.monotonic()
            result=dict(id=e.id,name=e.name,path=str(e.path),state=e.state,error=e.error,disk=e.disk,
                        ram=dict(tracked_bytes=None,scope='Tracked native allocations, excludes metadata and allocator overhead'))
            mapping=self._mapping(e)
            result['mapping']=mapping.to_dict() if mapping is not None else None
            result['engine']='collection' if (e.path/'collection.json').is_file() else 'anchor'
            result['visibility']='published' if result['engine']=='collection' else 'immediate'
            result['ordered_fields']=dict(getattr(e.index,'ordered_fields',{})) if e.index else {}
            result['capabilities']=dict(insert=True,update=True,delete=True,
                custom_ids=result['engine']=='collection',publish=result['engine']=='collection',
                deferred_replica=False)
            if e.index and e.state=='loaded':
                native=e.index.stats();f=native.get('fission',{})
                if result['engine']=='collection':
                    result.update(dim=e.index.dim,documents=e.index.count,allocated_documents=None,
                        cells=native.get('cells'),capacity=None,source='live',native=native)
                    result['ram']['tracked_bytes']=native.get('tracked_bytes')
                    if details:result['distribution']=None
                    return result
                from ._anchor_native import _lib
                base=int(_lib.anchor_index_bytes(e.index._handle))
                # The residual snapshot is counted by both current native
                # counters; count this shared allocation exactly once.
                tracked=base+int(f.get('owned_bytes',0))-int(native.get('residual_cache',{}).get('allocated_bytes',0))
                result.update(dim=e.index.dim,documents=native['active_count'],allocated_documents=native['allocated_count'],cells=f.get('cells'),capacity=e.index.fission_capacity if e.index.fission else None,source='live',native=native)
                result['ram']['tracked_bytes']=tracked
                result['ram']['centers_used_bytes']=f.get('center_bytes',0)
                result['ram']['centers_allocated_bytes']=f.get('center_allocated_bytes',0)
                if details:
                    counts,slots=e.index.cell_allocations() if e.index.fission else (None,None)
                    result['distribution']=distribution(counts,slots,result['capacity'],**paging)
            else:
                if e.state=='creating' and not (e.path/'meta.txt').exists():
                    result.update(dim=None,documents=0,cells=0,capacity=None,source='disk_snapshot')
                    if details:result['distribution']=None
                    return result
                snapshot=dict(e.snapshot) if e.state=='loading' and e.snapshot else offline_snapshot(e.path);counts=snapshot.pop('counts');slots=snapshot.pop('slots');result.update(snapshot)
                if details:result['distribution']=distribution(counts,slots,result.get('capacity'),**paging)
            return result

    def job(self,e,action,body=None):
        body=body or {}
        with self.lock:
            if self.closing:raise ValueError('Console is stopping')
            if any(j['index_id']==e.id and j['state'] in ('queued','running') for j in self.jobs.values()):raise ValueError('An operation is already running for this index')
            key=uuid.uuid4().hex
            job=dict(id=key,index_id=e.id,action=action,state='queued',started_at=time.time(),finished_at=None,error=None)
            self.jobs[key]=job
            # Retain a bounded history; never prune active jobs.
            finished=[k for k,j in self.jobs.items() if j['state'] in ('done','failed')]
            for k in finished[:-80]:self.jobs.pop(k,None)
        def run():
            with self.lock:job['state']='running'
            old_state=e.state
            try:
                if action=='load':
                    with e.guard:
                        if e.index:raise ValueError('Index is already loaded')
                        e.snapshot=offline_snapshot(e.path)
                        e.state='loading';e.error=None
                    from .anchors import AnchorIndex
                    # Do not hold the entry mutex through journal replay: inventory
                    # remains responsive, and conflicting operations are rejected.
                    if self.index_factory:index=self.index_factory(e.path,create=False,mapping=self._mapping(e))
                    elif (e.path/'collection.json').is_file():
                        from .collection import Collection
                        index=Collection(e.path)
                    else:index=AnchorIndex(e.path,e.path/'base.f16bin',live_dir=e.path/'live',residual_dir=e.path/'residual',auto_pack_bytes=0)
                    with self.group_lock,e.guard:e.index=index;e.state='loaded'
                elif action=='create':
                    e.state='creating'
                    from .anchors import AnchorIndex
                    if self.index_factory:index=self.index_factory(e.path,create=True,mapping=e.mapping,dim=int(body['dim']))
                    elif e.mapping is not None and body.get('engine')!='anchor':
                        from .collection import Collection
                        index=Collection.create(e.path,e.mapping)
                    else:index=AnchorIndex.create(e.path,int(body['dim']),auto_pack_bytes=0,
                        ordered_fields=dict(e.mapping.ordered_fields) if e.mapping else None)
                    if e.mapping is not None and not (e.path/'mapping.json').exists():
                        try:e.mapping.save(e.path/'mapping.json')
                        except BaseException:index.close();raise
                    with self.group_lock,e.guard:e.index=index;e.state='loaded'
                else:
                    with self.group_lock,e.guard:
                        if not e.index:raise ValueError('Load the index first')
                        self._close_anchor_group()
                        index=e.index
                        if action=='unload':e.index=None;e.state='unloading'
                        elif action in ('flush','pack'):e.state='flushing' if action=='flush' else 'packing'
                        else:raise ValueError('Unknown operation')
                    if action=='unload':index.close()
                    elif action=='flush':
                        if (e.path/'collection.json').is_file():index.publish()
                        else:index.flush_fission()
                    else:
                        if (e.path/'collection.json').is_file():raise ValueError('Use the collection maintenance API for consolidation')
                        index.pack_live()
                    with e.guard:e.state='unloaded' if action=='unload' else 'loaded'
                e.disk_at=0
                with self.lock:job['state']='done'
            except Exception as exc:
                with e.guard:e.state='error' if action in ('load','create') else old_state;e.error=str(exc)
                with self.lock:job.update(state='failed',error=str(exc))
            finally:
                with self.lock:job['finished_at']=time.time()
        self.pool.submit(run);return dict(job)

    def create(self,body):
        from .mapping import IndexMapping
        name=str(body.get('name','')).strip()
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9 _.-]{0,79}',name):raise ValueError('Use a short index name made of letters, digits, spaces, dots, dashes or underscores')
        mapping=IndexMapping.from_dict(body['mapping']) if 'mapping' in body else None
        if body.get('engine') not in (None,'anchor','collection'):raise ValueError('Unknown collection engine')
        if body.get('engine')=='collection' and mapping is None:raise ValueError('Mapped collections need a mapping')
        if body.get('engine')=='anchor' and mapping and mapping.text_fields:
            raise ValueError('Fission live accepts scalar metadata; use a mapped collection for full text')
        dim=body.get('dim',mapping.to_dict()['vector']['dimensions'] if mapping else None)
        if type(dim) is not int or not 1<=dim<=1024:raise ValueError('Dimension must be an integer in [1,1024]')
        if mapping is not None and dim!=mapping.to_dict()['vector']['dimensions']:
            raise ValueError('Dimension differs from the mapping')
        body={**body,'dim':dim}
        parent=self.allowed(body.get('root',str(self.roots[0])))
        path=self.allowed(parent/re.sub(r'[^a-zA-Z0-9_-]+','-',name).strip('-').lower())
        if path.exists():raise ValueError('That directory already exists')
        with self.lock:
            key=hashlib.sha256(str(path).encode()).hexdigest()[:16]
            if key in self.entries:raise ValueError('An index with that directory already exists in the catalog')
            e=Entry(key,name,path,state='creating',mapping=mapping);self.entries[key]=e;self.save()
        return e,self.job(e,'create',body)

    def close(self):
        with self.lock:self.closing=True
        self.pool.shutdown(wait=True)
        with self.group_lock:self._close_anchor_group()
        for e in list(self.entries.values()):
            with e.guard:
                if e.index:e.index.close();e.index=None


class ConsoleServer(ThreadingHTTPServer):
    daemon_threads=True
    def __init__(self,address,catalog,api_key=None):
        if address[0] not in ('127.0.0.1','localhost','::1') and not api_key:raise ValueError('Set FISSIONDB_API_KEY for a network bind')
        self.catalog=catalog;self.api_key=api_key;self.slots=threading.BoundedSemaphore(16)
        super().__init__(address,Handler)
    def process_request(self,request,client_address):
        if not self.slots.acquire(False):self.shutdown_request(request);return
        try:super().process_request(request,client_address)
        except Exception:self.slots.release();raise
    def process_request_thread(self,request,client_address):
        try:super().process_request_thread(request,client_address)
        finally:self.slots.release()


def anchor_where(entry,where):
    """Translate typed scalar predicates while retaining exact ordered fields."""
    from serve_anchors import native_where
    fields=getattr(entry.index,'ordered_fields',{})
    mapping=entry.mapping
    if mapping is None and (entry.path/'mapping.json').is_file():
        from .mapping import IndexMapping
        mapping=IndexMapping.load(entry.path/'mapping.json')
    if mapping and where is not None:
        where=mapping.validate_where(where)
        for field in set(where)&set(mapping.ordered_fields):
            if fields.get(field)!=mapping.ordered_fields[field]:raise ValueError('Native ordered metadata differs from mapping: '+field)
        where={key:(value if key in fields else value['eq'] if 'eq' in value else
                    value['in'] if 'in' in value else ('exists',)) for key,value in where.items()}
    return native_where(where,ordered_fields=fields)


def editable_document(entry,row):
    """Return exact JSON for the editor; do not round integer metadata in JS."""
    mapping=getattr(entry.index,'mapping',None) or entry.mapping
    if mapping is None and (entry.path/'mapping.json').is_file():
        from .mapping import IndexMapping
        mapping=IndexMapping.load(entry.path/'mapping.json')
    document=dict(row['metadata'])
    if mapping:
        if len(mapping.text_fields)>1:return None  # The combined body loses field boundaries.
        if mapping.text_fields:document[mapping.text_fields[0]]=row.get('text','')
        for field,spec in mapping.fields.items():
            if spec.type=='boolean' and field in document and isinstance(document[field],str):
                if document[field] not in ('true','false','True','False'):return None
                document[field]=document[field].lower()=='true'
    return json.dumps(document,ensure_ascii=False,allow_nan=False)


def document_page(entry,body):
    if not entry.index or entry.state!='loaded':raise ValueError('Load the index and wait for maintenance first')
    start=body.get('start_id',0);limit=body.get('limit',50)
    if type(start) is not int or type(limit) is not int:raise ValueError('Cursor and limit must be integers')
    from serve_anchors import native_where
    began=time.perf_counter()
    mapped=(entry.path/'collection.json').is_file()
    result=entry.index.documents(start_id=start,limit=limit,where=body.get('where') if mapped else anchor_where(entry,body.get('where')))
    if mapped:
        result=dict(result,next_cursor=result.get('next_id'),has_more=result.get('next_id') is not None,
                    total=entry.index.count,typed_metadata=True,original_types_preserved=False)
    fields=sorted({field for row in result['rows'] for field in row['metadata']})
    result.update(fields=fields[:200],fields_truncated=len(fields)>200,dimension=entry.index.dim,elapsed_ms=(time.perf_counter()-began)*1000)
    return result


class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def setup(self):super().setup();self.connection.settimeout(15)
    def reply(self,code,body,content_type='application/json'):
        raw=json.dumps(body,allow_nan=False).encode() if content_type=='application/json' else body
        self.send_response(code);self.send_header('Content-Type',content_type);self.send_header('Content-Length',str(len(raw)))
        self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Content-Security-Policy',"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'self'")
        self.end_headers();self.wfile.write(raw)
    def auth(self):
        host=urlsplit('http://'+self.headers.get('Host','')).hostname
        if not self.server.api_key and host not in ('localhost','127.0.0.1','::1'):
            self.reply(403,{'error':'Invalid local console host'});return False
        if self.server.api_key and not hmac.compare_digest(self.headers.get('X-API-Key','').encode(),self.server.api_key.encode()):
            self.reply(401,{'error':'API key required'});return False
        return True
    def handle_error(self,exc):
        if isinstance(exc,KeyError):code=404
        elif isinstance(exc,(ValueError,TypeError,OverflowError,json.JSONDecodeError)):code=400
        else:code=503
        self.reply(code,{'error':str(exc) or 'Index unavailable'})
    def do_GET(self):
        try:
            parts=urlsplit(self.path);path=unquote(parts.path)
            static={'/':'index.html','/app.js':'app.js','/documents.js':'documents.js','/style.css':'style.css',
                    '/workspace.js':'workspace.js','/workspace.css':'workspace.css',
                    '/discover.js':'discover.js','/discover.css':'discover.css',
                    '/vectors.js':'vectors.js','/vectors.css':'vectors.css'}
            if path in static:
                filename=static[path];types={'html':'text/html; charset=utf-8','js':'text/javascript; charset=utf-8','css':'text/css; charset=utf-8'}
                self.reply(200,(WEB/filename).read_bytes(),types[filename.split('.')[-1]]);return
            if not self.auth():return
            cat=self.server.catalog
            if path=='/api/indexes':
                pattern=parse_qs(parts.query).get('pattern',['*'])[0]
                self.reply(200,cat.inventory(pattern));return
            if path=='/api/mappings':
                pattern=parse_qs(parts.query).get('pattern',['*'])[0]
                self.reply(200,cat.mappings(pattern));return
            document=re.fullmatch(r'/api/indexes/([a-f0-9]{16})/documents/(\d+)',path)
            if document:
                entry=cat.get(document[1]);doc_id=int(document[2])
                with entry.guard:
                    page=document_page(entry,{'start_id':doc_id,'limit':1})
                    if not page['rows'] or page['rows'][0]['id']!=doc_id:raise KeyError('Unknown or deleted document')
                    result=page['rows'][0]
                    from .console_discover import _row
                    typed=_row(entry,result,entry.index.mapping if (entry.path/'collection.json').is_file() else None)
                    result.update(dimension=entry.index.dim,vector_preview=entry.index.get_vector(doc_id)[:16].tolist(),
                                  typed_metadata=typed['typed_metadata'],filter_values=typed['filter_values'],
                                  index=entry.name,index_id=entry.id,original_types_preserved=False)
                    if parse_qs(parts.query).get('vector')==['full']:
                        result['vector']=entry.index.get_vector(doc_id).tolist()
                        result['document_json']=editable_document(entry,result)
                        result['editable_document']=result['document_json'] is not None
                        if not result['editable_document']:
                            result['edit_note']='The original fields cannot be reconstructed; provide a complete replacement document'
                self.reply(200,result);return
            match=re.fullmatch(r'/api/indexes/([a-f0-9]{16})',path)
            if match:
                q=parse_qs(parts.query);offset=max(0,int(q.get('offset',['0'])[0]));limit=int(q.get('limit',['30'])[0])
                if not 1<=limit<=200:raise ValueError('Limit must be in [1,200]')
                self.reply(200,cat.describe(cat.get(match[1]),True,offset=offset,limit=limit,sort=q.get('sort',['size_desc'])[0]));return
            self.reply(404,{'error':'Unknown endpoint'})
        except Exception as exc:self.handle_error(exc)
    def do_POST(self):
        if not self.auth():return
        origin=self.headers.get('Origin')
        if self.headers.get('Sec-Fetch-Site')=='cross-site' or (origin and (urlsplit(origin).scheme not in ('http','https') or urlsplit(origin).netloc!=self.headers.get('Host'))):
            self.reply(403,{'error':'Cross-origin requests are not accepted'});return
        if self.headers.get_content_type()!='application/json' or self.headers.get('Transfer-Encoding'):
            self.reply(400,{'error':'Use application/json and Content-Length'});return
        try:
            length=int(self.headers.get('Content-Length','-1'))
            if not 0<=length<=8*1024*1024:raise ValueError('Body exceeds 8 MB')
            raw=self.rfile.read(length)
            if len(raw)!=length:raise ValueError('Truncated request')
            body=decode_json(raw)
            if not isinstance(body,dict):raise ValueError('Expected a JSON object')
            body=decode_text_fields(body)
            cat=self.server.catalog;path=urlsplit(self.path).path
            if path=='/api/discover':self.reply(200,{'found':cat.discover()});return
            if path=='/api/register':self.reply(200,{'id':cat.register(body['path'],body.get('name')).id});return
            if path=='/api/create':
                e,job=cat.create(body);self.reply(202,dict(id=e.id,job=job));return
            if path=='/api/indexes/delete-preview':
                self.reply(200,cat.preview_delete(body.get('pattern')));return
            if path=='/api/indexes/delete-confirm':
                self.reply(200,cat.confirm_delete(body.get('token'),body.get('confirmation')));return
            if path=='/api/search':
                self.reply(200,cat.search(body));return
            if path=='/api/documents/query':
                self.reply(200,cat.discover_query(body));return
            if path=='/api/query':
                from .query import compile_query
                compiled=compile_query(body.get('query'),parameters=body.get('parameters',{}))
                request=compiled.to_dict()
                request['pattern']=request.pop('index_pattern',request.get('pattern','*'))
                self.reply(200,cat.search(request));return
            m=re.fullmatch(r'/api/indexes/([a-f0-9]{16})/(load|unload|flush|pack|rename|remove|search|insert|documents|upsert|update|delete)',path)
            if not m:self.reply(404,{'error':'Unknown endpoint'});return
            e=cat.get(m[1]);action=m[2]
            if action in ('load','unload','flush','pack'):
                self.reply(202,{'job':cat.job(e,action)});return
            with e.guard:
                if action=='rename':
                    name=str(body.get('name','')).strip()
                    if not 1<=len(name)<=100:raise ValueError('Name must contain 1..100 characters')
                    with cat.lock:e.name=name;cat.save()
                    result={'renamed':True}
                elif action=='remove':
                    with cat.lock:
                        if e.index or any(j['index_id']==e.id and j['state'] in ('queued','running') for j in cat.jobs.values()):raise ValueError('Unload the index and wait for pending jobs first')
                        cat.entries.pop(e.id);cat.save()
                    result={'removed_from_catalog':True,'files_deleted':False}
                elif action=='documents':
                    result=document_page(e,body)
                elif action in ('upsert','update','delete'):
                    if not e.index or e.state!='loaded':raise ValueError('Load the index and wait for maintenance first')
                    doc_id=body.get('doc_id')
                    if type(doc_id) is not int or not 0<=doc_id<2**32-1:raise ValueError('Invalid document ID')
                    mapped=(e.path/'collection.json').is_file()
                    if mapped:
                        if action=='update':raise ValueError('Use upsert for a mapped collection')
                        receipt=(e.index.delete(doc_id,operation_id=body['operation_id']) if action=='delete' else
                                 e.index.upsert(doc_id,body['vector'],body['document'],operation_id=body['operation_id']))
                        result=asdict(receipt) if is_dataclass(receipt) else receipt
                    else:
                        if action=='upsert':raise ValueError('Fission assigns IDs on insert; use update to replace an existing ID')
                        if action=='delete':e.index.delete(doc_id)
                        else:
                            rows=e.index.documents(start_id=doc_id,limit=1)['rows']
                            if not rows or rows[0]['id']!=doc_id:raise ValueError('Unknown or deleted document; insert a new document instead')
                            metadata=body['document']
                            mapping=cat._mapping(e)
                            if mapping:
                                metadata=mapping.validate_document(metadata)
                                mapping.validate_vector(body['vector'])
                            e.index.update(doc_id,body['vector'],metadata)
                        result=dict(id=doc_id,durable=True,visible=True,visibility='immediate',operation=action)
                    e.disk_at=0
                elif action=='insert':
                    if not e.index or e.state!='loaded':raise ValueError('Load the index and wait for maintenance first')
                    if (e.path/'collection.json').is_file():raise ValueError('Use upsert with a document, vector and stable operation ID')
                    rows=body['vectors']
                    if not isinstance(rows,list) or not 1<=len(rows)<=256:raise ValueError('Insert 1..256 vectors per batch')
                    metadata=body.get('metadata')
                    mapping=cat._mapping(e)
                    if mapping:
                        metadata=[{} for _ in rows] if metadata is None else metadata
                        if not isinstance(metadata,list):raise ValueError('Metadata must be an array')
                        metadata=[mapping.validate_document(doc) for doc in metadata]
                        for vector in rows:mapping.validate_vector(vector)
                    ids=e.index.insert_batch(rows,metadata,idempotency_keys=body.get('idempotency_keys'),group_commit=True);e.disk_at=0
                    result=dict(ids=ids.tolist(),durable=True,visible=True,visibility='immediate')
                else:
                    if not e.index or e.state!='loaded':raise ValueError('Load the index and wait for maintenance first')
                    mapped=(e.path/'collection.json').is_file()
                    if mapped and ('nprobe' in body or 'rerank' in body):
                        raise ValueError('Mapped collection budgets are configured when opening the collection')
                    top=body.get('top_k',10);probes=body.get('nprobe',1024);rerank=body.get('rerank',400)
                    if any(type(v) is not int for v in (top,probes,rerank)) or not 1<=top<=rerank<=10000 or not 1<=probes<=65536:raise ValueError('Invalid search parameters')
                    mode=body.get('mode','vector')
                    if not mapped and mode!='vector':raise ValueError('Legacy index supports vector search only')
                    vector=(e.index.get_vector(int(body['doc_id'])) if 'doc_id' in body else body.get('vector')) if mode!='text' else None
                    from serve_anchors import native_where
                    started=time.perf_counter()
                    if not cat.search_slots.acquire(False):raise BlockingIOError('Search capacity exhausted; retry later')
                    try:
                        if mapped:
                            ids,scores,stats=e.index.search(vector=vector,text=body.get('text'),mode=mode,where=body.get('where'),top_k=top)
                        else:
                            with e.index.context(nprobe=probes,rerank=rerank,threads=1) as query:
                                ids,scores,stats=query.search(vector,top_k=top,where=anchor_where(e,body.get('where')))
                    finally:cat.search_slots.release()
                    result=dict(hits=[dict(id=int(i),score=float(s)) for i,s in zip(ids,scores)],stats=stats,
                                wall_ms=(time.perf_counter()-started)*1000,includes_context_setup=not mapped,mode=mode)
            self.reply(200,result)
        except Exception as exc:self.handle_error(exc)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root',action='append',required=True,help='Allowed collection root; repeat for multiple roots')
    p.add_argument('--state',default=str(Path.home()/'.local/state/fissiondb/console.json'))
    p.add_argument('--host',default='127.0.0.1');p.add_argument('--port',type=int,default=8090)
    p.add_argument('--discover',action='store_true');p.add_argument('--load',action='append',default=[])
    p.add_argument('--search-workers',type=int,default=1,help='Global native pattern-search workers (1..16)')
    p.add_argument('--search-contexts',type=int,default=64,help='Maximum cached native pattern-search contexts (1..256)')
    p.add_argument('--max-searches',type=int,default=2,help='Maximum concurrent admitted requests (1..16)')
    a=p.parse_args();cat=Catalog(a.root,a.state,search_workers=a.search_workers,search_contexts=a.search_contexts,max_searches=a.max_searches)
    if a.discover:cat.discover()
    for path in a.load:cat.job(cat.register(path),'load')
    server=ConsoleServer((a.host,a.port),cat,os.environ.get('FISSIONDB_API_KEY'))
    def stop(*_):threading.Thread(target=server.shutdown,daemon=True).start()
    signal.signal(signal.SIGTERM,stop);signal.signal(signal.SIGINT,stop)
    print(f'FissionDB Console · http://{a.host}:{server.server_port}',flush=True)
    try:server.serve_forever()
    finally:server.server_close();cat.close()

if __name__=='__main__':main()
