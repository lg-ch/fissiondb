"""Bounded, read-only journal + exact per-generation search audit.

No native index is opened. Every stored insert/update vector, metadata record,
receipt, checksum and routing chain is checked. Exact top10 is built by streaming
all additions once, while separately tracking all IDs ever changed in this trial.
"""
import argparse
from collections import Counter,defaultdict
from contextlib import ExitStack
import ctypes as C
import ctypes.util
from datetime import datetime,timezone
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import resource
import statistics
import struct
import time
import traceback

import numpy as np
from fissiondb._anchor_ordered import encode,schema
from fissiondb.metatypes import encode_meta
from protocol_helpers import publish,sha

HEADER=struct.Struct('<8Q');RECORD=struct.Struct('<8I4Q2IQ');BASE_TAGS=struct.Struct('<8s9Q')
MAGIC=0x314C564152474E4D;RMAGIC=0x31524c41
LIB=C.CDLL(ctypes.util.find_library('xxhash'))
LIB.XXH64.argtypes=[C.c_void_p,C.c_size_t,C.c_uint64];LIB.XXH64.restype=C.c_uint64
LIB.XXH64_createState.argtypes=[];LIB.XXH64_createState.restype=C.c_void_p
LIB.XXH64_freeState.argtypes=[C.c_void_p];LIB.XXH64_freeState.restype=C.c_int
LIB.XXH64_reset.argtypes=[C.c_void_p,C.c_uint64];LIB.XXH64_reset.restype=C.c_int
LIB.XXH64_update.argtypes=[C.c_void_p,C.c_void_p,C.c_size_t];LIB.XXH64_update.restype=C.c_int
LIB.XXH64_digest.argtypes=[C.c_void_p];LIB.XXH64_digest.restype=C.c_uint64


def need(ok,message):
    if not ok:raise AssertionError(message)


def xxh(data):return int(LIB.XXH64(data,len(data),0))


class XXH:
    def __init__(self,initial):
        self.handle=LIB.XXH64_createState();need(self.handle and LIB.XXH64_reset(self.handle,0)==0,'XXH allocation')
        self.update(initial)
    def update(self,data):need(LIB.XXH64_update(self.handle,data,len(data))==0,'XXH update')
    def digest(self):return int(LIB.XXH64_digest(self.handle))
    def close(self):
        if self.handle:LIB.XXH64_freeState(self.handle);self.handle=None


def fd_identity(fd):
    s=os.fstat(fd)
    return {'device':s.st_dev,'inode':s.st_ino,'bytes':s.st_size,'mtime_ns':s.st_mtime_ns,'ctime_ns':s.st_ctime_ns}


def pread(fd,size,offset):
    data=os.pread(fd,size,offset);need(len(data)==size,('Truncated input',size,offset))
    return data


def tags_for(metadata,fields):
    legacy={k:v for k,v in metadata.items() if k not in fields}
    tags=encode_meta(legacy,{})+encode(metadata,fields)
    return list(dict.fromkeys(t.encode('utf8') for t in tags))


def receipt_for(raw_vector,tags,source_id):
    token=hashlib.sha256(f'delayed-113m-{source_id}'.encode()).digest()
    h=hashlib.sha256(raw_vector.tobytes())
    for tag in sorted(tags):h.update(struct.pack('<I',len(tag)));h.update(tag)
    return token+h.digest()


def matches(meta,where):
    date=meta.get('published_at')
    return meta.get('bench_group2')==where['bench_group2'] and date is not None and where['published_at']['gte']<=date<where['published_at']['lt']


def top_merge(ids,scores,new_ids,new_scores,k=11):
    ids=np.concatenate((ids,np.asarray(new_ids,dtype=np.uint32)))
    scores=np.concatenate((scores,np.asarray(new_scores,dtype=np.float64)))
    need(len(ids)==len(scores),'Candidate length mismatch')
    order=np.lexsort((ids,-scores))[:k]
    return ids[order],scores[order]


def distribution(values):
    values=sorted(values)
    return {'count':len(values),'median':statistics.median(values),'p95':values[math.ceil(.95*len(values))-1],'max':values[-1]} if values else None


def memory():
    group=next(x.split(':',2)[2] for x in Path('/proc/self/cgroup').read_text().splitlines() if x.startswith('0:'))
    p=Path('/sys/fs/cgroup')/group.lstrip('/')
    result={'rss_peak_bytes':resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024}
    for name in ('memory.max','memory.peak','memory.swap.max','memory.swap.current'):
        value=(p/name).read_text().strip();result[name]=int(value) if value!='max' else value
    result['memory.events']={k:int(v) for k,v in (line.split() for line in (p/'memory.events').read_text().splitlines())}
    return result


class Sources:
    def __init__(self,config,stack):
        self.config=config;self.dim=config['dim'];self.base_n=config['corpus_count']
        paths={'base':Path(config['base']),
            'category':Path('/home/chatelet/fission-cascade-categories-113m-20261119/field-2.u32'),
            'date':Path('/home/chatelet/fission-cascade-ranges-113m-20261122/published_at.i64'),
            'valid':Path('/home/chatelet/fission-cascade-ranges-113m-20261122/published_at.valid8')}
        self.fd={};self.identities={};self.prefix_hashes={k:hashlib.sha256() for k in paths}
        for key,path in paths.items():
            fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW);stack.callback(os.close,fd)
            self.fd[key]=fd;self.identities[str(path)]=fd_identity(fd)
        need(struct.unpack('<II',pread(self.fd['base'],8,0))==(self.base_n,self.dim),'Source dimensions')
        for key,width,header in (('base',self.dim*2,8),('category',4,0),('date',8,0),('valid',1,0)):
            need(os.fstat(self.fd[key]).st_size==self.base_n*width+header,('Source length',key))
        self.native=C.CDLL(config['normalizer_library'])
        self.native.normalize_rows.argtypes=[C.c_void_p,C.c_int,C.c_int,C.c_int];self.native.normalize_rows.restype=C.c_int
        self.frozen_cache={};self.meta_cache={}
    def batch(self,first,count,*,hash_prefix=False):
        chunks={'base':pread(self.fd['base'],count*self.dim*2,8+first*self.dim*2),
            'category':pread(self.fd['category'],count*4,first*4),
            'date':pread(self.fd['date'],count*8,first*8),'valid':pread(self.fd['valid'],count,first)}
        if hash_prefix:
            for k,v in chunks.items():self.prefix_hashes[k].update(v)
        vectors=np.frombuffer(chunks['base'],'<f2').reshape(count,self.dim).astype('<f4')
        cats=np.frombuffer(chunks['category'],'<u4');dates=np.frombuffer(chunks['date'],'<i8');valid=np.frombuffer(chunks['valid'],'u1')
        need(np.all((cats==0)|(cats==1)) and np.all((valid==0)|(valid==1)),'Bad source metadata')
        metadata=[dict(bench_group2=f'g{int(c)}',**({'published_at':int(d)} if v else {})) for c,d,v in zip(cats,dates,valid)]
        return vectors,metadata,cats,dates,valid
    def metadata(self,row):
        if row not in self.meta_cache:self.meta_cache[row]=self.batch(row,1)[1][0]
        return self.meta_cache[row]
    def frozen(self,row):
        if row not in self.frozen_cache:
            raw=self.batch(row,1)[0].copy()
            need(self.native.normalize_rows(raw.ctypes.data,1,self.dim,0)==0,'Frozen normalizer failed')
            self.frozen_cache[row]=raw[0]
        return self.frozen_cache[row]


class Journal:
    def __init__(self,run,config,manifests,stack):
        live=Path(config['live']);self.fd={};self.before={}
        for name in ('live.lock','live.log','base-tags.bin','ordered-fields.json'):
            fd=os.open(live/name,os.O_RDONLY|os.O_NOFOLLOW);stack.callback(os.close,fd)
            if name in ('live.lock','live.log'):fcntl.flock(fd,fcntl.LOCK_SH|fcntl.LOCK_NB)
            self.fd[name]=fd;self.before[name]=fd_identity(fd)
        self.log=self.fd['live.log'];self.end=self.before['live.log']['bytes'];self.offset=64
        self.header=pread(self.log,64,0);h=HEADER.unpack(self.header)
        magic,version,fingerprint,base_n,dim,cells,copies,binding=h
        need(magic==MAGIC and 1<=version<=4 and base_n==config['corpus_count'] and dim==config['dim'],'Journal header')
        need(1<=copies<=4 and copies<=cells<=1_000_000,'Routing header bounds')
        self.heads=np.zeros(cells,dtype=np.uint64);self.cells=cells;self.copies=copies;self.dim=dim
        self.fields=schema(config['ordered_fields']);need(self.fields=={'published_at':'timestamp'},'Ordered schema')
        declaration=json.loads(pread(self.fd['ordered-fields.json'],self.before['ordered-fields.json']['bytes'],0))
        need(declaration=={'format':'fissiondb-anchor-ordered-v1','fields':self.fields},'Saved schema')
        bh=pread(self.fd['base-tags.bin'],80,0);bm,bv,bn,bf,count,index_bytes,index_hash,payload_bytes,file_bytes,bhash=BASE_TAGS.unpack(bh)
        need(bm==b'FISBTG01' and bv==1 and (bn,bf)==(base_n,fingerprint),'Base-tag header')
        need(bhash==xxh(bh[:72])==binding and index_bytes==count*280 and file_bytes==80+index_bytes+payload_bytes==self.before['base-tags.bin']['bytes'],'Base-tag binding/length')
        self.headers={};self.prefix={}
        for g,m in manifests.items():
            raw=bytes.fromhex(m['journal_header_hex']);need(len(raw)==64,'Generation header length')
            v=HEADER.unpack(raw);need(v[0]==h[0] and v[2:]==h[2:] and 1<=v[1]<=4,'Generation changed nonversion header')
            key=raw.hex();self.headers[g]=key
            if key not in self.prefix:
                self.prefix[key]=XXH(raw);stack.callback(self.prefix[key].close)
        self.sha=hashlib.sha256(self.header);self.records=0;self.kinds=Counter()
        self.vector_sha=hashlib.sha256();self.metadata_sha=hashlib.sha256();self.receipt_sha=hashlib.sha256()
        self.max_norm_error=0.;self.bit_identical=0;self.vectors_checked=0
    def take(self,kind):
        start=self.offset;rh=pread(self.log,80,start)
        rmagic,size,got,doc,*rest=RECORD.unpack(rh)
        cells=rest[:4];previous=rest[4:8];key_bytes,nkeys,checksum=rest[8:]
        need(rmagic==RMAGIC and got==kind and 80<=size<=80+self.dim*4+65536+64 and start+size<=self.end,('Record layout/kind',start,kind,got,size))
        payload=pread(self.log,size-80,start+80)
        need(xxh(rh[:72]+b'\0'*8+payload)==checksum,('Record checksum',start))
        whole=rh+payload;self.sha.update(whole)
        for state in self.prefix.values():state.update(whole)
        self.offset+=size;self.records+=1;self.kinds[kind]+=1
        return {'offset':start,'end':self.offset,'size':size,'kind':kind,'id':doc,
            'cells':cells,'previous':previous,'key_bytes':key_bytes,'nkeys':nkeys,'payload':payload}
    def vector_record(self,r,doc,metadata,raw_source,*,receipt=False):
        need(r['id']==doc and r['nkeys']<=256 and r['key_bytes']<=65536,'Vector record ID/bounds')
        extra=64 if receipt else 0
        need(r['size']==80+self.dim*4+extra+r['key_bytes'],'Vector record length')
        cells=r['cells'];previous=r['previous']
        need(len(set(cells[:self.copies]))==self.copies and all(0<=c<self.cells for c in cells[:self.copies]),'Invalid route')
        need(all(x==0 for x in cells[self.copies:]+previous[self.copies:]),'Unused route slots nonzero')
        for cell,old in zip(cells[:self.copies],previous[:self.copies]):
            need(int(self.heads[cell])==old,('Previous chain',doc,cell));self.heads[cell]=r['offset']
        tags=tags_for(metadata,self.fields);expected=b''.join(t+b'\0' for t in tags)
        need(r['nkeys']==len(tags) and r['payload'][self.dim*4+extra:]==expected,('Vector metadata',doc))
        if receipt:
            encoded=receipt_for(raw_source,tags,doc-HEADER.unpack(self.header)[3])
            need(r['payload'][self.dim*4:self.dim*4+64]==encoded,('Idempotency receipt',doc))
            self.receipt_sha.update(encoded)
        self.metadata_sha.update(struct.pack('<II',doc,len(expected)));self.metadata_sha.update(expected)
        vector=np.frombuffer(r['payload'][:self.dim*4],'<f4').copy();self.vector_sha.update(vector.tobytes())
        return vector
    def norm_check(self,actual,source):
        high=source.astype(np.float64);norm=np.sqrt(np.sum(high*high,axis=1))
        need(np.isfinite(high).all() and np.all(np.isfinite(norm)&(norm>0)),'Invalid source norm')
        expected=(high/norm[:,None]).astype('<f4');lower=expected.copy();upper=expected.copy()
        for _ in range(2):
            lower=np.nextafter(lower,np.float32(-np.inf));upper=np.nextafter(upper,np.float32(np.inf))
        need(np.isfinite(actual).all() and np.all(actual>=lower) and np.all(actual<=upper),'Stored normalization differs by >2ULP')
        need(np.all(actual[source==0]==0),'Nonzero normalized zero coordinate')
        need(np.all(np.abs(np.sum(actual.astype(np.float64)**2,axis=1)-1)<1e-6),'Nonunit stored vector')
        self.max_norm_error=max(self.max_norm_error,float(np.max(np.abs(actual.astype(np.float64)-expected.astype(np.float64)))))
        self.bit_identical+=int(np.sum(np.all(actual.view(np.uint32)==expected.view(np.uint32),axis=1)))
        self.vectors_checked+=len(actual)
    def snapshot(self,g,m,allocated,deleted,requests):
        native=m['native']
        need(self.offset==native['journal_end'] and allocated==native['total_count'] and len(deleted)==native['deleted'] and requests==native['requests'],('Generation snapshot',g))
        need(self.prefix[self.headers[g]].digest()==native['journal_xxh64'],('Generation journal prefix hash',g))
    def verify_unchanged(self):
        need(self.before=={name:fd_identity(fd) for name,fd in self.fd.items()},'Writer files changed during read-only audit')


def audit(run,output):
    run=Path(run).resolve();output=Path(output);output.mkdir(exist_ok=False)
    config=json.loads((run/'config.json').read_text());started=time.monotonic()
    manifests={int(p.stem[1:]):json.loads(p.read_text()) for p in sorted((run/'generations').glob('g*.json'))}
    need(sorted(manifests)==list(range(1,config['cycles']+2)),'Generation coverage')
    with np.load(config['truth'],allow_pickle=False) as t:truth={k:t[k] for k in t.files}
    cases=json.loads(Path(config['cases']).read_text())['cases'][0]['queries']
    need(truth['scores'].dtype==np.dtype('float64') and truth['normalized_queries'].dtype==np.dtype('float32'), 'Frozen truth arithmetic dtype mismatch')
    need(np.isfinite(truth['scores']).all() and np.isfinite(truth['normalized_queries']).all(), 'Nonfinite frozen truth')
    validation=list(map(int,np.flatnonzero(truth['splits']=='validation')))
    need(len(validation)==64 and [x['query_id'] for x in cases]==list(truth['query_ids']),'Truth/cases alignment')
    query_matrix=truth['normalized_queries'][validation].astype(np.float64)
    batches=[json.loads(line) for line in (run/'batches.jsonl').read_text().splitlines()]
    mutations=[json.loads(line) for line in (run/'mutations.jsonl').read_text().splitlines()]
    state_mut=[x for x in mutations if 'sequence' in x];retry_mut=[x for x in mutations if 'sequence' not in x]
    base=config['corpus_count'];count=config['insertions'];width=config['dim'];cycle_rows=config['rows_per_cycle']
    need(count==config['cycles']*cycle_rows and len(batches)*256==count,'Insert coverage')
    need(len(state_mut)==8*config['cycles'] and len(retry_mut)==config['cycles'],'Mutation coverage')
    special_frozen={4*c+i for c in range(config['cycles']) for i in range(3)}
    special_live={base+cycle_rows*c+i for c in range(config['cycles']) for i in range(3)}
    special=special_frozen|special_live
    need(len(special_frozen)<90,'Frozen top100 coverage insufficient')
    offsets=np.zeros(count,dtype=np.uint64);gen_oracles={};gen_states={};gen_cards={}
    before_sources={}
    with ExitStack() as stack:
        sources=Sources(config,stack);before_sources=dict(sources.identities)
        journal=Journal(run,config,manifests,stack)
        current={doc:{'id':doc,'source_id':doc,'metadata':sources.metadata(doc),'deleted':False,'vector':sources.frozen(doc)} for doc in special_frozen}
        ids_top=[];scores_top=[];cards=np.empty(64,dtype=np.int64)
        for qi,ordinal in enumerate(validation):
            ids=truth['ids'][0,ordinal];scores=truth['scores'][0,ordinal]
            keep=~np.isin(ids,list(special_frozen));need(int(keep.sum())>=11,'Unaffected frozen top100 exhausted')
            ids,scores=top_merge(np.empty(0,np.uint32),np.empty(0,np.float64),ids[keep],scores[keep])
            ids_top.append(ids);scores_top.append(scores)
            cards[qi]=int(truth['eligible_counts'][0,ordinal])-sum(matches(current[doc]['metadata'],cases[ordinal]['where']) for doc in special_frozen)
        deleted=set();allocated=base;requests=0;maintenance=0;mutation_index=0
        def record_generation(g):
            m=manifests[g];journal.snapshot(g,m,allocated,deleted,requests)
            need(m['insertions']==allocated-base and m['mutation_events']==mutation_index,'Manifest logical prefix')
            expected_checks=[]
            touched={r['id'] for r in state_mut[:mutation_index]}
            for doc in sorted(touched):
                state=current[doc];expected_checks.append({k:state[k] for k in ('id','source_id','metadata','deleted')})
            need(sorted(m['checks'],key=lambda x:x['id'])==expected_checks,('Manifest checks differ from reconstructed journal',g))
            state_copy={doc:{**state,'vector':state['vector'].copy()} for doc,state in current.items()}
            gen_states[g]=state_copy;oracles={};cardinality={}
            for qi,ordinal in enumerate(validation):
                extra=[s for doc,s in current.items() if doc<allocated and not s['deleted'] and matches(s['metadata'],cases[ordinal]['where'])]
                ex_ids=[s['id'] for s in extra]
                ex_scores=[float(np.dot(query_matrix[qi],s['vector'].astype(np.float64))) for s in extra]
                ids,scores=top_merge(ids_top[qi],scores_top[qi],ex_ids,ex_scores)
                need(len(ids)>=11 and len(set(map(int,ids)))==len(ids),'Oracle top11 uniqueness')
                oracles[ordinal]={'ids':list(map(int,ids[:10])),'scores':list(map(float,scores[:10])),
                    'eligible_count':int(cards[qi])+len(extra),'boundary_gap':float(scores[9]-scores[10])}
                cardinality[ordinal]=int(cards[qi])+len(extra)
            gen_oracles[g]=oracles;gen_cards[g]=cardinality
            publish(output/f'g{g:04d}-oracle.json',{'generation':g,'count':allocated,'journal_end':journal.offset,
                'deleted':len(deleted),'requests':requests,'special_state':[{k:v for k,v in state.items() if k!='vector'} for state in state_copy.values()],
                'oracles':oracles,'exactness':'Unchanged exact frozen top100 minus all future changed IDs; all unchanged live additions scored; all current special IDs reinserted at this generation.'})
        record_generation(1)
        for bi,batch in enumerate(batches):
            first=bi*256
            need(batch['sequence']==bi and batch['source_first']==first and batch['count']==256 and batch['ids_first']==base+first,'Batch ledger shape')
            source,metadata,cats,dates,valid=sources.batch(first,256,hash_prefix=True)
            actual=np.empty((256,width),np.float32)
            for j in range(256):
                doc=base+first+j;r=journal.take(6)
                actual[j]=journal.vector_record(r,doc,metadata[j],source[j],receipt=True)
                offsets[first+j]=r['offset'];allocated+=1;requests+=1
                if doc in special_live:
                    current[doc]={'id':doc,'source_id':first+j,'metadata':metadata[j],'deleted':False,'vector':actual[j].copy()}
            journal.norm_check(actual,source)
            st=batch['snapshot']
            need(st['allocated_count']==allocated and st['journal_bytes']==journal.offset and st['deleted_count']==len(deleted) and st['idempotency_records']==requests and st['maintenance_bytes']==maintenance,'Batch native snapshot mismatch')
            scores=query_matrix@actual.astype(np.float64).T
            all_ids=np.arange(base+first,base+first+256,dtype=np.uint32)
            ordinary=~np.isin(all_ids,list(special_live))
            for qi,ordinal in enumerate(validation):
                where=cases[ordinal]['where']
                keep=ordinary&(cats==int(where['bench_group2'][1]))&(valid!=0)&(dates>=where['published_at']['gte'])&(dates<where['published_at']['lt'])
                cards[qi]+=int(keep.sum())
                ids_top[qi],scores_top[qi]=top_merge(ids_top[qi],scores_top[qi],all_ids[keep],scores[qi,keep])
            if allocated-base==count or (allocated-base)%cycle_rows==0:
                cycle=(allocated-base)//cycle_rows
                where=cases[validation[(cycle-1)%64]]['where']
                inside={'bench_group2':where['bench_group2'],'published_at':where['published_at']['gte']+cycle}
                outside={'bench_group2':'g1' if inside['bench_group2']=='g0' else 'g0','published_at':where['published_at']['lt']}
                for group,root in enumerate((4*(cycle-1),base+cycle_rows*(cycle-1))):
                    planned=[('metadata',root,inside,None),('update',root+1,outside,2_000_000+cycle*7919+group*11),('delete',root+2,None,None),('delete',root+2,None,None)]
                    for operation,doc,meta,source_id in planned:
                        row=state_mut[mutation_index];mutation_index+=1
                        need(row['sequence']==mutation_index and (row['operation'],row['id'],row['metadata'],row['source_id'])==(operation,doc,meta,source_id),'Mutation plan mismatch')
                        need(doc in current and doc<allocated,'Mutation before allocation')
                        prior=current[doc]
                        if operation=='delete':
                            if doc not in deleted:
                                r=journal.take(4)
                                need(r['size']==84 and r['id']==0 and r['cells']==[1,0,0,0] and r['previous']==[0,0,0,0] and r['nkeys']==r['key_bytes']==0 and struct.unpack('<I',r['payload'])[0]==doc,'Delete record mismatch')
                                maintenance+=r['size'];deleted.add(doc)
                            current[doc]={**prior,'deleted':True}
                        elif operation=='metadata':
                            need(doc not in deleted,'Metadata changed deleted ID')
                            r=journal.take(2);tags=tags_for(meta,journal.fields);expected=b''.join(t+b'\0' for t in tags)
                            need(r['id']==doc and r['size']==80+len(expected) and r['payload']==expected and r['nkeys']==len(tags) and r['key_bytes']==len(expected) and r['cells']==r['previous']==[0,0,0,0],'Metadata record mismatch')
                            journal.metadata_sha.update(struct.pack('<II',doc,len(expected)));journal.metadata_sha.update(expected)
                            maintenance+=r['size'];current[doc]={**prior,'metadata':meta}
                        else:
                            need(doc not in deleted,'Update changed deleted ID')
                            r=journal.take(7);raw=sources.batch(source_id,1)[0]
                            need(hashlib.sha256(raw[0].tobytes()).hexdigest()==row['input_vector_sha256'],'Mutation input source SHA')
                            actual_update=journal.vector_record(r,doc,meta,raw[0]);journal.norm_check(actual_update[None,:],raw)
                            maintenance+=r['size'];current[doc]={'id':doc,'source_id':source_id,'metadata':meta,'deleted':False,'vector':actual_update}
                        reconstructed={k:current[doc][k] for k in ('id','source_id','metadata','deleted')}
                        need(row['after']==reconstructed,'Mutation after-state mismatch')
                        state=row['snapshot']
                        need(state['journal_bytes']==journal.offset and state['allocated_count']==allocated and state['deleted_count']==len(deleted) and state['idempotency_records']==requests and state['maintenance_bytes']==maintenance,'Mutation snapshot mismatch')
                retry=retry_mut[cycle-1]
                need(retry['cycle']==cycle and retry['id']==retry['retry_id']==base+cycle_rows*(cycle-1)+2 and retry['update_deleted_rejected'] and retry['journal_bytes']==journal.offset,'Idempotent/deleted retry ledger')
                record_generation(cycle+1)
                publish(output/'progress.json',{'insertions_audited':allocated-base,'generation':cycle+1,'journal_offset':journal.offset,'seconds':time.monotonic()-started},replace=(output/'progress.json').exists())
        need(journal.offset==journal.end and allocated==base+count and mutation_index==len(state_mut),'Unexpected final journal tail')
        need(journal.records==count+6*config['cycles'],'Physical record count mismatch')
        pergen=defaultdict(list);latencies=defaultdict(list);all_recall=[];max_score_error=0.;all_flags=True;sequence=0
        first_interval=json.loads((run/'clock.json').read_text())['t0_ns']
        last_interval=json.loads((run/f'first-response-{config["cycles"]+1:04d}.json').read_text())['time_ns']
        concurrent=[];concurrent_latency=[];macro=defaultdict(list)
        with (run/'queries.jsonl').open() as raw,(output/'audited-queries.jsonl').open('x') as out:
            for line in raw:
                row=json.loads(line);g=row['generation'];ordinal=row['ordinal'];m=manifests[g];o=gen_oracles[g][ordinal]
                need(row['sequence']==sequence and ordinal==validation[sequence%64],'Raw panel sequence')
                need(row['query_id']==cases[ordinal]['query_id'] and row['predicate']==cases[ordinal]['id'],'Raw query case identity')
                need(row['manifest_sha256']==sha(run/'generations'/f'g{g:04d}.json'),'Raw manifest SHA')
                snap=row['stats']['snapshot']
                need(snap['count']==m['native']['total_count'] and snap['journal_bytes']==m['native']['journal_end'] and snap['deleted_count']==m['native']['deleted'] and snap['filter_cardinality']==o['eligible_count'],'Query snapshot/cardinality')
                ids=row['ids'];scores=row['scores']
                need(len(ids)==len(scores)==10 and len(set(ids))==10 and all(type(doc)==int and 0<=doc<snap['count'] for doc in ids),'Returned IDs')
                need(all(math.isfinite(x) for x in scores) and all(a>=b for a,b in zip(scores,scores[1:])),'Returned score order')
                q=truth['normalized_queries'][ordinal].astype(np.float64)
                for doc,score in zip(ids,scores):
                    if doc in special:
                        need(doc in gen_states[g],('Unallocated special hit',g,doc))
                        state=gen_states[g][doc];need(not state['deleted'],('Deleted hit',g,doc))
                        meta=state['metadata'];vector=state['vector']
                    elif doc<base:
                        meta=sources.metadata(doc);vector=sources.frozen(doc)
                    else:
                        src=doc-base;meta=sources.metadata(src)
                        vector=np.frombuffer(pread(journal.log,width*4,int(offsets[src])+80),'<f4')
                    need(matches(meta,cases[ordinal]['where']),('Wrong category/date hit',g,doc))
                    error=abs(float(score)-float(np.dot(q,vector.astype(np.float64))))
                    need(error<=3e-6,('Returned score mismatch',g,doc,error));max_score_error=max(max_score_error,error)
                recall=len(set(ids)&set(o['ids']))/10
                in_interval=first_interval<=row['start_ns']<=last_interval
                if in_interval:concurrent.append(recall);concurrent_latency.append(row['total_ms']);macro[ordinal].append(recall)
                pergen[g].append(recall);latencies[g].append(row['total_ms']);all_recall.append(recall)
                out.write(json.dumps({'sequence':sequence,'generation':g,'ordinal':ordinal,'recall10':recall,
                    'oracle_ids':o['ids'],'eligible_count':o['eligible_count'],'boundary_gap':o['boundary_gap'],
                    'numeric_boundary_ambiguous':o['boundary_gap']<=6e-6,
                    'raw_ids_scores_validated':True,'in_offered_to_final_visibility_interval':in_interval})+'\n')
                sequence+=1
            out.flush();os.fsync(out.fileno())
        need(sorted(pergen)==sorted(manifests) and all(len(x)>=64 for x in pergen.values()),'Query generation coverage')
        need(len(macro)==64,'Concurrent64 query coverage')
        journal.verify_unchanged()
        for path,before in before_sources.items():
            fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
            try:need(fd_identity(fd)==before,'Source changed during audit')
            finally:os.close(fd)
        journal_report={'status':'pass','insertions':count,'updates':2*config['cycles'],'metadata_replacements':2*config['cycles'],
            'unique_deletes':2*config['cycles'],'repeat_deletes':2*config['cycles'],'mutation_calls':mutation_index,
            'records':journal.records,'record_kinds':dict(journal.kinds),'journal_bytes':journal.end,
            'finaljournal_sha256':journal.sha.hexdigest(),'all_record_checksums':True,'all_route_previous_chains':True,
            'all_metadata_exact':True,'all_idempotency_tokens_and_payloads_exact':True,'all_ack_boundaries_exact':True,
            'all_generation_prefix_hashes_exact':True,'vectors_checked':journal.vectors_checked,
            'vectors_bit_identical_to_independent_float64_normalization':journal.bit_identical,
            'normalization_ulp_tolerance':2,'maximum_normalization_error':journal.max_norm_error,
            'stored_vector_sha256':journal.vector_sha.hexdigest(),'metadata_sha256':journal.metadata_sha.hexdigest(),
            'receipt_sha256':journal.receipt_sha.hexdigest(),'source_prefix_sha256':{k:v.hexdigest() for k,v in sources.prefix_hashes.items()},
            'source_identities':before_sources,'writer_file_identities':journal.before,'all_inputs_read_only':True,
            'writer_excluded_by_shared_directory_and_journal_locks':True,'offset_array_bytes':int(offsets.nbytes),
            'stream_vector_block_rows':256,'maximum_changed_ID_state':len(special)}
        publish(output/'journal-audit.json',journal_report)
        result={'status':'pass','utc':datetime.now(timezone.utc).isoformat(),'scope':'Every journal record plus exact64-query oracle at every published generation',
            'raw_queries_sha256':sha(run/'queries.jsonl'),'rawqueries_sha256':sha(run/'queries.jsonl'),
            'finaljournal_sha256':journal.sha.hexdigest(),'total_query_count':sequence,'query_count':sequence,
            'generations_coverage':sorted(pergen),'per_generation':{str(g):{'queries':len(pergen[g]),'recall10':statistics.mean(pergen[g]),'latency_ms':distribution(latencies[g]),'count':manifests[g]['native']['total_count']} for g in pergen},
            'recall10_all':statistics.mean(all_recall),'recall10_offered_to_final_visibility':statistics.mean(concurrent),
            'recall10_equal_query_offered_to_final_visibility':statistics.mean(statistics.mean(v) for v in macro.values()),
            'query_count_offered_to_final_visibility':len(concurrent),'latency_ms_offered_to_final_visibility':distribution(concurrent_latency),
            'maximum_returned_score_error':max_score_error,'all_raw_ids_scores_validated':True,'all_snapshot_cardinalities_exact':True,
            'audited_queries_path':str((output/'audited-queries.jsonl').resolve()),'audited_queries_sha256':sha(output/'audited-queries.jsonl'),
            'journal_audit_path':str((output/'journal-audit.json').resolve()),'journal_audit_sha256':sha(output/'journal-audit.json'),
            'oracle_files':{str(p.resolve()):sha(p) for p in sorted(output.glob('g*-oracle.json'))},
            'input_hashes':{str(p):sha(p) for p in [run/'config.json',run/'batches.jsonl',run/'mutations.jsonl',Path(config['truth']),Path(config['cases']),Path(config['normalizer_library'])]},
            'auditor_sha256':sha(Path(__file__)),'seconds':time.monotonic()-started,'memory':memory(),
            'exactness':'AllfuturechangedIDs excluded from unchanged aggregate and reinserted in their generation-current state, including original frozen state before its mutation. Every live vector scored. Frozen exacttop100 retains>=88 unaffected entries, sufficient for top10. Tie policy score descending then ID ascending.'}
        publish(output/'report.json',result)
        return result


def main():
    p=argparse.ArgumentParser();p.add_argument('run',type=Path);p.add_argument('--attempt',default='a1');a=p.parse_args()
    run=a.run.resolve();out=run/f'oracle-{a.attempt}'
    try:
        result=audit(run,out)
        publish(run/'oracle-audit.json',result)
        print(json.dumps(result,allow_nan=False),flush=True)
    except BaseException as exc:
        if out.exists() and not (out/'failed.json').exists():
            publish(out/'failed.json',{'error':repr(exc),'traceback':traceback.format_exc(),'time_ns':time.monotonic_ns(),'auditor_sha256':sha(Path(__file__))})
        raise

if __name__=='__main__':main()
