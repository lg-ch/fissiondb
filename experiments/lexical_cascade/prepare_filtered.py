#!/usr/bin/env python3
"""Private offline metadata extension of the aligned1M hybrid experiment.

No source database/vector/index is modified. Metadata are explicitly synthetic;
no text, token, BMW posting, residual, representative or document ID is rebuilt.
The otherwise prohibited nonempty-schema migration is restricted to this new
offline copy, with one atomic generation change and complete content proofs.
"""
import os
os.environ.update(OMP_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1')
import argparse
import ctypes as C
import hashlib
import json
from pathlib import Path
import resource
import shutil
import sqlite3
import struct
import sys
import time
import uuid
from itertools import zip_longest

import numpy as np

HERE=Path(__file__).resolve().parent
ROOT=HERE.parents[1]
sys.path.insert(0,str(HERE))
sys.path.insert(0,str(ROOT/'scripts'))
sys.path.insert(0,str(HERE.parent/'residual_cascade'))
from fissiondb import _ordered_meta
from fissiondb.metatypes import encode_meta
import compact_payloads as P

MEMORY_LIMIT=1_000_000_000
GROUP2='bench_group2'
GROUP100='bench_group100'
DATE='bench_published_at'
ORDERED={DATE:'timestamp'}
SEEDS={GROUP2:0xA24BAED4963EE407,GROUP100:0x9FB21C651E98DF25,
       DATE:0xC13FA9A902A6328F,'date_presence':0x91E10DA5C79E7B1D,
       'query':0xD1B54A32D192ED03}
MASK64=(1<<64)-1
DATE_BASE_US=1_577_836_800_000_000
MINUTE_US=60_000_000
DATE_BUCKETS=1_000_000
CASE_IDS=('unfiltered','cat50','cat1','date1','date01','cat_and_date')
IMMUTABLE_TABLES=('documents','bmw_terms','bmw_tails','bmw_headers','bmw_data',
                  'postings_config','postings_data','postings_docsize','postings_idx')


def copy_exact_bounded(source,target,progress=None,flush_bytes=32*1024**2):
    """Bound dirty page cache as well as Python RSS during a large file copy.

    A final-only fsync can accumulate more dirty pages than a1GB cgroup can
    reclaim. Sync and release each32MiB interval, including the input cache.
    Source bytes are read only; any interruption leaves an unpublished copy.
    """
    if flush_bytes<1:raise ValueError('Positive flush interval required')
    digest=hashlib.sha256();written=pending=0
    with Path(source).open('rb') as incoming,Path(target).open('xb') as outgoing:
        def release():
            outgoing.flush();os.fdatasync(outgoing.fileno())
            os.posix_fadvise(outgoing.fileno(),0,0,os.POSIX_FADV_DONTNEED)
            os.posix_fadvise(incoming.fileno(),0,0,os.POSIX_FADV_DONTNEED)
        for data in iter(lambda:incoming.read(min(1024**2,flush_bytes)),b''):
            digest.update(data);outgoing.write(data);written+=len(data);pending+=len(data)
            if pending>=flush_bytes:
                release();pending=0
                if progress:progress(written)
        release()
    return digest.hexdigest()


def splitmix64(value):
    value=(int(value)+0x9E3779B97F4A7C15)&MASK64
    value=((value^(value>>30))*0xBF58476D1CE4E5B9)&MASK64
    value=((value^(value>>27))*0x94D049BB133111EB)&MASK64
    return value^(value>>31)


def mixed(ids,seed):
    values=(ids^np.uint64(seed))+np.uint64(0x9E3779B97F4A7C15)
    values=(values^(values>>np.uint64(30)))*np.uint64(0xBF58476D1CE4E5B9)
    values=(values^(values>>np.uint64(27)))*np.uint64(0x94D049BB133111EB)
    return values^(values>>np.uint64(31))


def raw_chunk(start,stop):
    ids=np.arange(start,stop,dtype='<u8')
    presence=(mixed(ids,SEEDS['date_presence'])%np.uint64(100)!=0).astype('u1')
    date=(DATE_BASE_US+(mixed(ids,SEEDS[DATE])%np.uint64(DATE_BUCKETS)).astype('<i8')*MINUTE_US)
    date[presence==0]=0
    return {GROUP2:(mixed(ids,SEEDS[GROUP2])%np.uint64(2)).astype('<u4'),
            GROUP100:(mixed(ids,SEEDS[GROUP100])%np.uint64(100)).astype('<u4'),
            DATE:date.astype('<i8')},presence


def raw_fields():
    result={}
    for name,kind,dtype,cardinality in ((GROUP2,'category','<u4',2),(GROUP100,'category','<u4',100),
                                       (DATE,'timestamp','<i8',None)):
        suffix='u32' if kind=='category' else 'i64'
        value=dict(name=name,kind=kind,dtype=dtype,raw_values=f'metadata/{name}.{suffix}',
            raw_validity=f'metadata/{name}.present.u8',native_path=f'columns/{name}.'+('cat' if kind=='category' else 'rng'))
        value.update(path=value['raw_values'],presence=value['raw_validity'],column=value['native_path'])
        if cardinality:
            value.update(cardinality=cardinality,category_map={'g'+str(i):i for i in range(cardinality)})
        result[name]=value
    return result


def write_raw(study,documents):
    target=study/'metadata';target.mkdir(exist_ok=False)
    fields=raw_fields();streams={}
    try:
        for name,field in fields.items():
            streams[name]=((study/field['raw_values']).open('xb'),(study/field['raw_validity']).open('xb'))
        for start in range(0,documents,65536):
            stop=min(start+65536,documents);values,present=raw_chunk(start,stop)
            for name,(raw,valid) in streams.items():
                raw.write(values[name].tobytes());valid.write(present.tobytes() if name==DATE else bytes([1])*(stop-start))
        for pair in streams.values():
            for stream in pair:stream.flush();os.fsync(stream.fileno())
    finally:
        for pair in streams.values():
            for stream in pair:stream.close()
    for field in fields.values():
        field['sha256']=P.file_hash(study/field['raw_values'])
        field['presence_sha256']=P.file_hash(study/field['raw_validity'])
    manifest=dict(version=1,documents=documents,origin='synthetic',ordered_fields=ORDERED,
        columns=fields,fields=list(fields.values()),category_maps={n:f['category_map'] for n,f in fields.items() if f['kind']=='category'},
        generator=dict(algorithm='splitmix64-v1',input='local stable document ID, not global source row or query relevance',
            seeds={k:hex(v) for k,v in SEEDS.items()},date_base_us=DATE_BASE_US,minute_us=MINUTE_US,
            date_buckets=DATE_BUCKETS,date_presence='mix(local_id xor date_presence_seed) %100 !=0',
            category_presence='all present',category_missing_sentinel=4294967295,
            ordered_missing='presence byte0; raw value0 is ignored',query_selection='SHA256 of fission-filter-v1:QUERY_ID, first8bytes little-endian'))
    P.save(study/'fields.json',manifest)
    return manifest


def load_raw_fields(study):
    study=Path(study);manifest=json.loads((study/'fields.json').read_text());n=manifest['documents'];result={}
    for name,field in manifest['columns'].items():
        path=study/field['raw_values'];valid=study/field['raw_validity']
        if path.stat().st_size!=n*np.dtype(field['dtype']).itemsize or valid.stat().st_size!=n:
            raise ValueError('Wrong raw metadata lengths')
        result[name]=dict(values=np.memmap(path,mode='r',dtype=field['dtype'],shape=(n,)),
            present=np.memmap(valid,mode='r',dtype='u1',shape=(n,)),kind=field['kind'],metadata=field)
    return result


def close_raw(columns):
    for column in columns.values():
        for name in ('values','present'):
            value=column[name]
            if getattr(value,'_mmap',None) is not None:value._mmap.close()


def load_metadata(study):
    """Return public binding metadata; never open mutable SQLite or native code."""
    return json.loads((Path(study)/'report.json').read_text())


def where_for_query(query_id):
    value=int.from_bytes(hashlib.sha256(('fission-filter-v1:'+str(query_id)).encode()).digest()[:8],'little')
    wide=splitmix64(value^SEEDS['query'])%(DATE_BUCKETS-10000+1)
    rare=splitmix64(value^SEEDS[DATE])%(DATE_BUCKETS-1000+1)
    def interval(lo,width):return {DATE:{'gte':DATE_BASE_US+lo*MINUTE_US,'lt':DATE_BASE_US+(lo+width)*MINUTE_US}}
    cat={GROUP2:'g'+str(value%2)}
    return dict(unfiltered={},cat50=cat,cat1={GROUP100:'g'+str((value>>1)%100)},
        date1=interval(wide,10000),date01=interval(rare,1000),cat_and_date=cat|interval(wide,10000))


def mask_for_where(where,columns):
    """Preparation counter only; exhaustive GT uses its own independent mask."""
    n=len(next(iter(columns.values()))['values']);mask=np.ones(n,dtype=bool)
    for name,condition in where.items():
        column=columns[name];mask&=column['present']!=0
        if column['kind']=='category':
            mask&=column['values']==column['metadata']['category_map'][condition]
        else:
            mask&=(column['values']>=condition['gte'])&(column['values']<condition['lt'])
    return mask


def make_cases(study,panel):
    columns=load_raw_fields(study)
    try:
        targets=dict(zip(CASE_IDS,(1,.5,.01,.0099,.00099,.00495)))
        result=[]
        for case in CASE_IDS:
            rows=[]
            for query in panel['queries']:
                where=where_for_query(query['id'])[case]
                ids=np.flatnonzero(mask_for_where(where,columns)).astype('<u4')
                rows.append(dict(query_id=query['id'],where=where,eligible_count=len(ids),
                    selectivity=len(ids)/len(next(iter(columns.values()))['values']),
                    eligible_ids_sha256=hashlib.sha256(ids.tobytes()).hexdigest()))
            result.append(dict(id=case,target_selectivity=targets[case],queries=rows))
        manifest=dict(version=1,metadata_origin='synthetic',selection='Only stable query IDs and published seeds; no score, vector, GT or qrel used.',
            eligible_id_encoding='ascending uint32 little-endian without header',cases=result)
        P.save(study/'cases.json',manifest);return manifest
    finally:close_raw(columns)


class RowHash:
    def __init__(self):self.digest=hashlib.sha256();self.count=0
    def add(self,row):
        self.digest.update(struct.pack('<Q',len(row)))
        for value in row:P.field(self.digest,value)
        self.count+=1
    def result(self):return dict(rows=self.count,sha256=self.digest.hexdigest())


def immutable_proof(connection):
    result={}
    for name in IMMUTABLE_TABLES:
        sql=connection.execute('SELECT sql FROM sqlite_schema WHERE name=?',(name,)).fetchone()[0]
        if 'WITHOUT ROWID' in sql.upper():
            columns=list(connection.execute('PRAGMA table_info('+P.quoted(name)+')'))
            order=','.join(P.quoted(r[1]) for r in sorted(columns,key=lambda r:r[5]) if r[5])
            query='SELECT * FROM '+P.quoted(name)+' ORDER BY '+order
        else:query='SELECT rowid,* FROM '+P.quoted(name)+' ORDER BY rowid'
        result[name]=P.rows_hash(connection.execute(query))
    return result


def schema(connection):
    return {r[1]:tuple(r) for r in connection.execute('SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name')}


def synthetic_key(key):
    return any(key.startswith(name+'=') or key==name+':*' for name in (GROUP2,GROUP100))


def migrate_private(connection,columns,documents,progress=None):
    config=dict(connection.execute('SELECT key,value FROM config'))
    generation=int(config['generation']);state=json.loads(config['block_max_wand'])
    if (state['generation']!=generation or state['documents']!=documents
            or connection.execute('PRAGMA user_version').fetchone()[0]!=1 or 'ordered_fields' in config):
        raise ValueError('Requires the closed schema1 aligned source with current BMW state')
    if connection.execute("SELECT 1 FROM metadata WHERE key GLOB 'bench_group*' LIMIT 1").fetchone():
        raise ValueError('Synthetic metadata names already exist')
    if connection.execute('SELECT count(*),min(id),max(id) FROM documents').fetchone()!=(documents,0,documents-1):
        raise ValueError('Documents must use dense local IDs0..N-1')
    connection.execute('PRAGMA foreign_keys=ON')
    connection.execute('BEGIN IMMEDIATE')
    try:
        connection.execute("CREATE TABLE ordered_values (doc_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,field TEXT NOT NULL,key BLOB NOT NULL CHECK(typeof(key)='blob' AND length(key)=8),PRIMARY KEY(doc_id,field)) WITHOUT ROWID")
        for start in range(0,documents,4096):
            stop=min(documents,start+4096);ordinary=[];ordered=[]
            for doc in range(start,stop):
                values={name:'g'+str(int(columns[name]['values'][doc])) for name in (GROUP2,GROUP100)}
                ordinary.extend((doc,key) for key in sorted(encode_meta(values)))
                if columns[DATE]['present'][doc]:
                    ordered.append((doc,DATE,_ordered_meta.key(int(columns[DATE]['values'][doc]),'timestamp')))
            connection.executemany('INSERT INTO metadata VALUES (?,?)',ordinary)
            connection.executemany('INSERT INTO ordered_values VALUES (?,?,?)',ordered)
            if progress and (stop==documents or stop%65536==0):progress(dict(stage='sqlite_metadata',documents=stop,total=documents))
        next_generation=generation+1;state['generation']=next_generation
        connection.execute("UPDATE config SET value=? WHERE key='generation'",(str(next_generation),))
        connection.execute("UPDATE config SET value=? WHERE key='block_max_wand'",(json.dumps(state),))
        connection.execute("INSERT INTO config VALUES ('ordered_fields',?)",(json.dumps(ORDERED,sort_keys=True),))
        connection.execute('PRAGMA user_version=2');connection.execute('COMMIT')
    except BaseException:
        if connection.in_transaction:connection.execute('ROLLBACK')
        raise
    return generation,next_generation


def verify_sql_raw(connection,columns,documents,legacy_expected):
    legacy=RowHash();categories=RowHash();expected_categories=RowHash();ordered=RowHash()
    for doc in range(documents):
        for key in sorted([name+':*' for name in (GROUP2,GROUP100)]+[
                name+'=g'+str(int(columns[name]['values'][doc])) for name in (GROUP2,GROUP100)]):
            expected_categories.add((doc,key))
    for row in connection.execute('SELECT doc_id,key FROM metadata ORDER BY doc_id,key'):
        (categories if synthetic_key(row[1]) else legacy).add(row)
    if legacy.result()!=legacy_expected or categories.result()!=expected_categories.result():
        raise RuntimeError('Legacy/category SQL metadata differ from verified raw columns')
    def expected_ordered():
        for doc in range(documents):
            if columns[DATE]['present'][doc]:
                value=int(columns[DATE]['values'][doc])
                # Independent signed-int sortable encoding; do not reuse the
                # writer's _ordered_meta.key implementation in this proof.
                key=((value&MASK64)^(1<<63)).to_bytes(8,'big')
                yield doc,DATE,key
    rows=connection.execute('SELECT doc_id,field,key FROM ordered_values ORDER BY doc_id,field')
    for actual,expected in zip_longest(rows,expected_ordered()):
        if actual!=expected:raise RuntimeError('Ordered SQL/raw value or presence mismatch')
        ordered.add(actual)
    return dict(legacy_metadata=legacy.result(),category_rows=categories.result(),ordered_rows=ordered.result(),
        sql_raw_verified=True,method='Every SQL metadata row checked; independent raw signed-int key encoder; omitted ordered values match presence0.')


def build_columns(study,library,progress):
    from range_api import bind
    from category_run import info
    columns=json.loads((study/'fields.json').read_text())['columns'];out=study/'columns';out.mkdir(exist_ok=False)
    lib=bind(library);started=time.monotonic();handle=lib.sc_open(os.fsencode(study/'cascade256-subset'),os.fsencode(study/'base.f16bin'))
    if not handle:raise RuntimeError('Cannot open the immutable source cascade')
    reports={};opening=time.monotonic()-started
    try:
        for name,field in columns.items():
            progress(dict(stage='native_column',field=name));started=time.monotonic();target=study/field['native_path']
            if field['kind']=='category':code=lib.sc_category_build(handle,os.fsencode(study/field['raw_values']),os.fsencode(target),field['cardinality'])
            else:code=lib.sc_range_build(handle,os.fsencode(study/field['raw_values']),os.fsencode(study/field['raw_validity']),os.fsencode(target),3)
            elapsed=time.monotonic()-started
            if code:raise RuntimeError('Native column build failed: '+name+' code='+str(code))
            opener=lib.sc_category_open if field['kind']=='category' else lib.sc_range_open
            closer=lib.sc_category_close if field['kind']=='category' else lib.sc_range_close
            column=opener(handle,os.fsencode(target))
            if not column:raise RuntimeError('Cannot reopen native column: '+name)
            try:
                if field['kind']=='category':details=info(lib,column)
                else:
                    values=(C.c_uint64*6)()
                    if lib.sc_range_info(column,values):raise RuntimeError('Invalid range column')
                    details=dict(zip(('documents','cells','kind','file_bytes','resident_bytes','direct'),map(int,values)))
                if details['documents']!=json.loads((study/'fields.json').read_text())['documents']:raise RuntimeError('Column document count mismatch')
                reports[name]=dict(seconds=elapsed,info=details,sha256=P.file_hash(target),identity=P.identity(target))
            finally:closer(column)
        progress(dict(stage='prefix_page_checksums'))
        for suffix,args,restype in (('build',[C.c_void_p,C.c_char_p],C.c_int),('open',[C.c_void_p,C.c_char_p],C.c_void_p),
                                   ('close',[C.c_void_p],None),('info',[C.c_void_p,C.POINTER(C.c_uint64)],C.c_int)):
            fn=getattr(lib,'sc_prefix_pages_'+suffix);fn.argtypes=args;fn.restype=restype
        target=out/'prefix-pages.bin';started=time.monotonic()
        if lib.sc_prefix_pages_build(handle,os.fsencode(target)):raise RuntimeError('Prefix-page checksum build failed')
        elapsed=time.monotonic()-started;pages=lib.sc_prefix_pages_open(handle,os.fsencode(target))
        if not pages:raise RuntimeError('Cannot reopen prefix-page checksums')
        try:
            values=(C.c_uint64*3)()
            if lib.sc_prefix_pages_info(pages,values):raise RuntimeError('Invalid prefix-page checksums')
            page_report=dict(seconds=elapsed,info=dict(zip(('pages','resident_bytes','file_bytes'),map(int,values))),
                identity=P.identity(target),sha256=P.file_hash(target))
        finally:lib.sc_prefix_pages_close(pages)
    finally:lib.sc_close(handle)
    return dict(opening_seconds=opening,columns=reports,pages=page_report)


def bounded_memory():
    sample=P.memory_state();events=dict(x.split() for x in sample['memory.events'].splitlines())
    if not 990000000<=int(sample['memory.max'])<=MEMORY_LIMIT or sample['memory.swap.max']!='0' or int(events['oom']) or int(events['oom_kill']):
        raise RuntimeError('Preparation needs decimal1GB total, no swap, no OOM')
    group=next(line.split('::',1)[1] for line in Path('/proc/self/cgroup').read_text().splitlines() if line.startswith('0::'))
    stats=dict(line.split() for line in (Path('/sys/fs/cgroup')/group.lstrip('/')/'memory.stat').read_text().splitlines())
    sample['memory.stat']={key:int(stats[key]) for key in ('anon','file','file_dirty','file_writeback','kernel')}
    return sample


def validate_preparation(study,verify_hashes=False):
    study=Path(study).resolve();report=load_metadata(study)
    if not report['verified'] or not report['sql_raw_verified'] or not report['source_unchanged']:
        raise ValueError('Unverified filtered preparation')
    for name,key in (('fields.json','fields_sha256'),('cases.json','cases_sha256'),('panel.json','panel_sha256')):
        if P.file_hash(study/name)!=report[key]:raise ValueError('Manifest changed: '+name)
    for path,expected in report['output_identities'].items():
        if P.identity(Path(path))!=expected:raise ValueError('Prepared input changed: '+path)
    for path,expected in report['source_identities'].items():
        if P.identity(Path(path))!=expected:raise ValueError('Original source changed: '+path)
    if verify_hashes:
        for path,expected in report['output_sha256'].items():
            if P.file_hash(Path(path))!=expected:raise ValueError('Prepared SHA failed: '+path)
    P.checkpointed(Path(report['database']['path']))
    return report


def prepare(source_study,output):
    bounded_memory();os.sched_setaffinity(0,{17});started=time.monotonic()
    code_files=[Path(__file__).resolve(),HERE/'compact_payloads.py',ROOT/'scripts/fissiondb/_ordered_meta.py',
                ROOT/'scripts/fissiondb/metatypes.py',HERE.parent/'residual_cascade/range_api.py',
                HERE.parent/'residual_cascade/category_run.py',HERE.parent/'residual_cascade/static_run.py']
    code_sha256={str(path):P.file_hash(path) for path in code_files}
    source_study=source_study.resolve();output=output.resolve()
    if output.exists():raise FileExistsError(output)
    source_db=source_study/'lexical-layouts/compact.db';P.checkpointed(source_db)
    original=json.loads((source_study/'report.json').read_text())
    layout=json.loads((source_study/'lexical-layouts/report.json').read_text())
    if not layout['verified'] or original['documents']!=1000000:raise ValueError('Expected the proven aligned1M compact source')
    for path,expected in original['output_identities'].items():
        if P.identity(Path(path))!=expected:raise ValueError('Original aligned source changed')
    if P.identity(source_db)!=layout['copies']['compact']['identity']:raise ValueError('Compact source changed')
    panel_source=source_study/'final-study/panel.json'
    panel=json.loads(panel_source.read_text())
    if len(panel['queries'])!=80 or len({r['id'] for r in panel['queries']})!=80 or sum(r['split']=='calibration' for r in panel['queries'])!=16:
        raise ValueError('Expected the unchanged16cal/64val panel')
    source_paths=[source_db,panel_source,source_study/'report.json',source_study/'lexical-layouts/report.json',
        source_study/'base.f16bin']+[source_study/'cascade256-subset'/n for n in ('meta.bin','prefix.bin','suffix.bin')]
    source_paths += [source_study/'final-layout-results'/n for n in ('bmw-native.so','cascade256.so')]
    sources={str(path):P.identity(path) for path in source_paths}
    working=output.with_name('.'+output.name+'.preparing-'+uuid.uuid4().hex);working.mkdir()
    phases={}
    def progress(value):P.save(working/'progress.json',dict(value,elapsed_seconds=time.monotonic()-started));print(json.dumps(value),flush=True)
    def phase(name,fn):
        progress(dict(stage=name));begin=time.monotonic();value=fn();phases[name]=time.monotonic()-begin;bounded_memory();return value
    try:
        if phase('verify_compact_source_sha256',lambda:P.file_hash(source_db))!=layout['compact_sha256']:
            raise RuntimeError('Compact source SHA changed before copying')
        def copy_progress(written):
            if written%(256*1024**2)==0:
                progress(dict(stage='copy_compact_database',bytes_copied=written,memory=bounded_memory()))
        actual=phase('copy_compact_database',lambda:copy_exact_bounded(source_db,working/'text.db',copy_progress))
        if actual!=layout['compact_sha256']:raise RuntimeError('Source bytes disagree with compact proof')
        (working/'base.f16bin').symlink_to(source_study/'base.f16bin')
        (working/'cascade256-subset').symlink_to(source_study/'cascade256-subset',target_is_directory=True)
        shutil.copy2(panel_source,working/'panel.json')
        libraries={}
        for name in ('bmw-native.so','cascade256.so'):
            source=source_study/'final-layout-results'/name;target=working/name
            shutil.copy2(source,target);libraries[name]=P.file_hash(target)
            if libraries[name]!=P.file_hash(source):raise RuntimeError('Native library copy failed')
        fields=phase('generate_synthetic_raw',lambda:write_raw(working,1000000))
        raw=load_raw_fields(working)
        connection=P.connect(working/'text.db')
        try:
            config_before=dict(connection.execute('SELECT key,value FROM config'));schema_before=schema(connection)
            before=phase('prove_original_tables',lambda:immutable_proof(connection))
            legacy_before=phase('hash_original_metadata',lambda:P.rows_hash(connection.execute('SELECT doc_id,key FROM metadata ORDER BY doc_id,key')))
            old_generation,new_generation=phase('offline_metadata_transaction',lambda:migrate_private(connection,raw,1000000,progress))
            after=phase('prove_unchanged_text_and_postings',lambda:immutable_proof(connection))
            if before!=after:raise RuntimeError('Text/FTS/BMW/DF/tails changed')
            sql_raw=phase('verify_all_sql_raw_metadata',lambda:verify_sql_raw(connection,raw,1000000,legacy_before))
            current_schema=schema(connection)
            if any(current_schema.get(name)!=value for name,value in schema_before.items()) or set(current_schema)-set(schema_before)!={'ordered_values'}:
                raise RuntimeError('Unexpected schema mutation')
            config_after=dict(connection.execute('SELECT key,value FROM config'))
            expected=dict(config_before);expected['generation']=str(new_generation)
            state=json.loads(expected['block_max_wand']);state['generation']=new_generation
            expected['block_max_wand']=json.dumps(state);expected['ordered_fields']=json.dumps(ORDERED,sort_keys=True)
            if config_after!=expected or new_generation!=3912:raise RuntimeError('Unexpected configuration/projection mutation')
            if connection.execute('PRAGMA quick_check').fetchall()!=[('ok',)]:raise RuntimeError('Private SQLite check failed')
            if connection.execute('PRAGMA journal_mode=WAL').fetchall()!=[('wal',)]:raise RuntimeError('Cannot restore WAL')
        finally:connection.close();close_raw(raw)
        P.checkpointed(working/'text.db')
        phase('count_fixed_predicates',lambda:make_cases(working,panel))
        native=phase('build_native_columns_and_pages',lambda:build_columns(working,working/'cascade256.so',progress))
        for name,field in fields['columns'].items():
            field['native_sha256']=native['columns'][name]['sha256']
            field['native_identity']=native['columns'][name]['identity']
        fields['fields']=list(fields['columns'].values());P.save(working/'fields.json',fields)
        progress(dict(stage='final_provenance'))
        if {str(path):P.identity(path) for path in source_paths}!=sources or P.file_hash(source_db)!=layout['compact_sha256']:
            raise RuntimeError('Original inputs changed')
        if any(P.file_hash(Path(path))!=expected for path,expected in code_sha256.items()):
            raise RuntimeError('Preparation implementation changed while running')
        for name,field in fields['columns'].items():
            if P.file_hash(working/field['raw_values'])!=field['sha256'] or P.file_hash(working/field['raw_validity'])!=field['presence_sha256']:
                raise RuntimeError('Raw metadata changed during native build')
        files=[working/n for n in ('text.db','panel.json','fields.json','cases.json','bmw-native.so','cascade256.so')]
        files+=list((working/'metadata').iterdir())+list((working/'columns').iterdir())
        identities={str(output/f.relative_to(working)):P.identity(f) for f in files}
        hashes={str(output/f.relative_to(working)):P.file_hash(f) for f in files}
        for name in ('base.f16bin','cascade256-subset/meta.bin','cascade256-subset/prefix.bin','cascade256-subset/suffix.bin'):
            identities[str(output/name)]=P.identity(working/name)
        columns={name:dict(field,raw_values=str(output/field['raw_values']),raw_validity=str(output/field['raw_validity']),
            native_path=str(output/field['native_path'])) for name,field in fields['columns'].items()}
        report=dict(version=1,verified=True,complete=True,documents=1000000,text_generation=new_generation,
            prior_text_generation=old_generation,ordered_fields=ORDERED,columns=columns,
            metadata_origin='synthetic',sql_raw_verified=True,source_unchanged=True,
            database=dict(path=str(output/'text.db'),identity=P.identity(working/'text.db'),sha256=hashes[str(output/'text.db')]),
            base_path=str(output/'base.f16bin'),base_identity=P.identity(working/'base.f16bin'),base_sha256=original['vectors']['sha256'],
            cascade_path=str(output/'cascade256-subset'),pages=str(output/'columns/prefix-pages.bin'),
            pages_file=dict(native['pages'],bytes=native['pages']['identity']['size']),
            fields_sha256=hashes[str(output/'fields.json')],cases_sha256=hashes[str(output/'cases.json')],panel_sha256=hashes[str(output/'panel.json')],
            output_identities=identities,output_sha256=hashes,source_identities=sources,source_database_sha256=actual,
            libraries=libraries,code_sha256=code_sha256,proof=dict(immutable_before=before,immutable_after=after,metadata=sql_raw,
                configuration_before=config_before,configuration_after=config_after),native_build=native,
            phase_seconds=phases,total_seconds=time.monotonic()-started,peak_rss_bytes=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024,
            memory_cgroup=bounded_memory(),affinity=sorted(os.sched_getaffinity(0)),
            notes=['Synthetic metadata independent of texts, vectors and judgments; exact selectivities are published per query.',
                   'Offline migration of a private closed copy only; schema2 and text/BMW generation advance atomically.',
                   'Every original text/FTS/BMW row and every legacy metadata row are hash-verified unchanged.',
                   'All synthetic SQL metadata values/presence are checked against raw columns; native builders consume those same verified raw files.',
                   'Native cells and vectors remain symlinks to immutable aligned sources; prefix-page checksums are a new separate sidecar.',
                   'This preparation does not establish query recall, latency or semantic relevance.'])
        P.save(working/'report.json',report);progress(dict(stage='complete',verified=True));P.sync_directory(working)
        os.rename(working,output);P.sync_directory(output.parent)
        return report
    except BaseException as error:
        progress(dict(stage='failed',error=repr(error)));raise


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-study',type=Path,default=Path('/home/chatelet/fission-bm25-cascade-1m-20261122'))
    parser.add_argument('--output',type=Path,default=Path('/home/chatelet/fission-hybrid-filters-1m-20261122'))
    args=parser.parse_args();print(json.dumps(prepare(args.source_study,args.output),indent=2))


if __name__=='__main__':main()
