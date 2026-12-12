"""Complete four-generation synthetic journal/oracle trial, independently ranked."""
import copy
import hashlib
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch
import numpy as np
import offline_oracle as a


def raw_rows(first,count,dim=8):
    rows=np.arange(first,first+count,dtype=np.float64)[:,None]+1
    cols=np.arange(dim,dtype=np.float64)[None,:]+1
    return (np.sin(rows*cols*.37)+np.cos(rows*cols*.11)).astype(np.float32)


def units(raw):return (raw.astype(np.float64)/np.linalg.norm(raw.astype(np.float64),axis=1)[:,None]).astype(np.float32)


class FakeSources:
    def __init__(self,config,stack):
        self.config=config;self.identities={};self.prefix_hashes={k:hashlib.sha256() for k in ('base','category','date','valid')}
    def batch(self,first,count,hash_prefix=False):
        raw=raw_rows(first,count);cats=np.arange(first,first+count,dtype=np.uint32)%2
        dates=np.full(count,150,np.int64);valid=np.ones(count,np.uint8)
        meta=[{'bench_group2':f'g{int(c)}','published_at':150} for c in cats]
        if hash_prefix:
            for k,v in zip(self.prefix_hashes,(raw,cats,dates,valid)):self.prefix_hashes[k].update(v.tobytes())
        return raw,meta,cats,dates,valid
    def metadata(self,row):return self.batch(row,1)[1][0]
    def frozen(self,row):return units(raw_rows(row,1))[0]


def make_trial(run):
    base=200;dim=8;cycles=4;cycle_rows=256;total=cycles*cycle_rows
    live=run/'writer';live.mkdir();(live/'live.lock').write_bytes(b'')
    fields={'published_at':'timestamp'};declaration={'format':'fissiondb-anchor-ordered-v1','fields':fields}
    (live/'ordered-fields.json').write_text(json.dumps(declaration))
    bh=a.BASE_TAGS.pack(b'FISBTG01',1,base,111,0,0,0,0,80,0);binding=a.xxh(bh[:72]);bh=bh[:72]+struct.pack('<Q',binding)
    (live/'base-tags.bin').write_bytes(bh)
    oldheader=a.HEADER.pack(a.MAGIC,3,111,base,dim,3,2,binding);newheader=a.HEADER.pack(a.MAGIC,4,111,base,dim,3,2,binding)
    rng=np.random.default_rng(832);queries=units(rng.normal(size=(80,dim)).astype(np.float32))
    cases=[{'query_id':str(i),'id':f'predicate{i%2}','where':{'bench_group2':f'g{i%2}','published_at':{'gte':100,'lt':200}}} for i in range(80)]
    config={'corpus_count':base,'dim':dim,'cycles':cycles,'rows_per_cycle':cycle_rows,'insertions':total,
        'live':str(live),'truth':str(run/'truth.npz'),'cases':str(run/'cases.json'),'ordered_fields':fields,
        'normalizer_library':str(run/'normalizer-placeholder')}
    (run/'normalizer-placeholder').write_bytes(b'fake normalizer only in synthetic test')
    source=FakeSources(config,None);base_vectors=units(raw_rows(0,base))
    truth_ids=np.empty((1,80,100),np.uint32);truth_scores=np.empty((1,80,100),np.float64)
    for qi,case in enumerate(cases):
        ids=np.asarray([doc for doc in range(base) if a.matches(source.metadata(doc),case['where'])],np.uint32)
        scores=queries[qi].astype(np.float64)@base_vectors[ids].astype(np.float64).T
        order=np.lexsort((ids,-scores));truth_ids[0,qi]=ids[order];truth_scores[0,qi]=scores[order]
    np.savez(run/'truth.npz',queries=queries,normalized_queries=queries,ids=truth_ids,scores=truth_scores,
        splits=np.asarray(['calibration']*16+['validation']*64),query_ids=np.asarray([str(i) for i in range(80)]),eligible_counts=np.full((1,80),100,np.int64))
    (run/'cases.json').write_text(json.dumps({'cases':[{'queries':cases}]}));(run/'config.json').write_text(json.dumps(config))
    (run/'generations').mkdir();body=bytearray();heads=[0,0,0];allocated=base;deleted=set();requests=0;maintenance=0
    batches=[];mutations=[];sequence=0;changed={};gen_states={};manifests={}
    allstate={doc:{'id':doc,'source_id':doc,'metadata':source.metadata(doc),'deleted':False,'vector':base_vectors[doc]} for doc in range(base)}
    def record(kind,doc,metadata=None,raw=None,src=None):
        nonlocal body,maintenance
        extra=64 if kind==6 else 0;tags=[];keys=b'';payload=b'';cells=[0,0,0,0];previous=[0,0,0,0]
        if kind in (6,7):
            cells=[0,1,0,0];previous=[heads[0],heads[1],0,0];payload=units(raw[None,:])[0].tobytes()
        if kind in (2,6,7):
            tags=a.tags_for(metadata,fields);keys=b''.join(t+b'\0' for t in tags)
            if extra:payload+=a.receipt_for(raw,tags,src)
            payload+=keys
        if kind==4:cells=[1,0,0,0];payload=struct.pack('<I',doc);doc=0
        header=a.RECORD.pack(a.RMAGIC,80+len(payload),kind,doc,*cells,*previous,len(keys),len(tags),0)
        value=header+payload;value=value[:72]+struct.pack('<Q',a.xxh(value))+value[80:]
        if kind in (6,7):heads[0]=heads[1]=64+len(body)
        body.extend(value)
        if kind in (2,4,7):maintenance+=len(value)
    def snapshot():return {'allocated_count':allocated,'journal_bytes':64+len(body),'deleted_count':len(deleted),'idempotency_records':requests,'maintenance_bytes':maintenance}
    def generation(g):
        header=oldheader if g==1 else newheader
        manifest={'generation':g,'cycle':g-1,'insertions':allocated-base,'mutation_events':sequence,
            'journal_header_hex':header.hex(),'checks':list(changed.values()),
            'native':{'generation':g,'total_count':allocated,'journal_end':64+len(body),'deleted':len(deleted),'requests':requests,'journal_xxh64':a.xxh(header+body)}}
        (run/'generations'/f'g{g:04d}.json').write_text(json.dumps(manifest));manifests[g]=manifest
        gen_states[g]=copy.deepcopy(allstate)
    generation(1)
    for cycle in range(1,cycles+1):
        first=(cycle-1)*cycle_rows;raw,meta,*_=source.batch(first,256)
        for i in range(256):
            doc=base+first+i;record(6,doc,meta[i],raw[i],first+i)
            allstate[doc]={'id':doc,'source_id':first+i,'metadata':meta[i],'deleted':False,'vector':units(raw[i:i+1])[0]}
            allocated+=1;requests+=1
        batches.append({'sequence':cycle-1,'source_first':first,'count':256,'ids_first':base+first,'snapshot':snapshot()})
        where=cases[16+cycle-1]['where'];inside={'bench_group2':where['bench_group2'],'published_at':100+cycle}
        outside={'bench_group2':'g1' if inside['bench_group2']=='g0' else 'g0','published_at':200}
        for group,root in enumerate((4*(cycle-1),base+first)):
            for op,doc,metadata,src in [('metadata',root,inside,None),('update',root+1,outside,2_000_000+cycle*7919+group*11),('delete',root+2,None,None),('delete',root+2,None,None)]:
                sequence+=1;raw_update=source.batch(src,1)[0][0] if src is not None else None
                if op=='metadata':record(2,doc,metadata);allstate[doc]['metadata']=metadata
                elif op=='update':
                    record(7,doc,metadata,raw_update);allstate[doc]={'id':doc,'source_id':src,'metadata':metadata,'deleted':False,'vector':units(raw_update[None,:])[0]}
                elif doc not in deleted:record(4,doc);deleted.add(doc);allstate[doc]['deleted']=True
                after={k:v for k,v in allstate[doc].items() if k!='vector'};changed[doc]=copy.deepcopy(after)
                mutations.append({'sequence':sequence,'operation':op,'id':doc,'metadata':metadata,'source_id':src,
                    'input_vector_sha256':hashlib.sha256(raw_update.tobytes()).hexdigest() if src is not None else None,'after':after,'snapshot':snapshot()})
        mutations.append({'operation':'idempotency_and_no_resurrection_check','cycle':cycle,'id':base+first+2,'retry_id':base+first+2,'update_deleted_rejected':True,'journal_bytes':64+len(body)})
        generation(cycle+1)
    (live/'live.log').write_bytes(newheader+body)
    (run/'batches.jsonl').write_text(''.join(json.dumps(x)+'\n' for x in batches))
    (run/'mutations.jsonl').write_text(''.join(json.dumps(x)+'\n' for x in mutations))
    raw=[];seq=0
    for g,state in gen_states.items():
        for ordinal in range(16,80):
            eligible=[doc for doc,s in state.items() if not s['deleted'] and a.matches(s['metadata'],cases[ordinal]['where'])]
            vectors=np.asarray([state[doc]['vector'] for doc in eligible],np.float64)
            scores=queries[ordinal].astype(np.float64)@vectors.T;eligible=np.asarray(eligible,np.uint32)
            order=np.lexsort((eligible,-scores))[:10];m=manifests[g]
            raw.append({'sequence':seq,'generation':g,'ordinal':ordinal,'query_id':str(ordinal),'predicate':cases[ordinal]['id'],
                'manifest_sha256':a.sha(run/'generations'/f'g{g:04d}.json'),'ids':list(map(int,eligible[order])),
                'scores':list(map(float,scores[order])),'total_ms':1.,'start_ns':seq+1,
                'stats':{'snapshot':{'count':m['native']['total_count'],'journal_bytes':m['native']['journal_end'],'deleted_count':m['native']['deleted'],'filter_cardinality':len(eligible)}}})
            seq+=1
    (run/'queries.jsonl').write_text(''.join(json.dumps(x)+'\n' for x in raw))
    (run/'clock.json').write_text(json.dumps({'t0_ns':0}));(run/'first-response-0005.json').write_text(json.dumps({'time_ns':100000}))


class CompleteTrial(unittest.TestCase):
    def test_complete_four_generation_stream_matches_independent_full_rank(self):
        with tempfile.TemporaryDirectory() as d:
            run=Path(d);make_trial(run)
            with patch.object(a,'Sources',FakeSources):result=a.audit(run,run/'oracle-a1')
            self.assertEqual(result['status'],'pass');self.assertEqual(result['total_query_count'],320)
            self.assertEqual(result['recall10_all'],1.0);self.assertEqual(result['generations_coverage'],[1,2,3,4,5])
            proof=json.loads((run/'oracle-a1/journal-audit.json').read_text())
            self.assertEqual(proof['insertions'],1024);self.assertEqual(proof['mutation_calls'],32)
            self.assertEqual(proof['unique_deletes'],8);self.assertEqual(proof['records'],1048)

if __name__=='__main__':unittest.main(verbosity=2)
