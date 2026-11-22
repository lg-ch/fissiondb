#!/usr/bin/env python3
"""Private ordered-index preparation and live-write costs under a 1 GB cgroup.

Never mutates the source study. Each write comparison starts from a new exact
copy; index creation, copying, opening, ingestion and checkpointing are separate.
"""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time

import bench_hybrid as B
import compact_payloads as P
from prepare_filtered import copy_exact_bounded

INDEX = 'ordered_values_by_range'


def connect(path):
    c = sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro', uri=True)
    c.execute('PRAGMA cache_size=-8192')
    c.execute('PRAGMA mmap_size=0')
    c.execute('PRAGMA temp_store=FILE')
    return c


def logical_proof(c):
    schema = c.execute('SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name').fetchall()
    proof = dict(schema=P.rows_hash(r for r in schema if r[1] != INDEX), tables={},
                 application_id=c.execute('PRAGMA application_id').fetchone()[0],
                 user_version=c.execute('PRAGMA user_version').fetchone()[0])
    for kind, name, _, sql in schema:
        if kind != 'table' or (sql and 'CREATE VIRTUAL TABLE' in sql.upper()):
            continue
        table = P.quoted(name)
        if sql and 'WITHOUT ROWID' in sql.upper():
            columns = list(c.execute('PRAGMA table_info('+table+')'))
            keys = [r[1] for r in sorted(columns, key=lambda r:r[5]) if r[5]]
            if not keys:
                raise ValueError('Missing primary key: '+name)
            query = 'SELECT * FROM '+table+' ORDER BY '+','.join(map(P.quoted, keys))
        else:
            query = 'SELECT rowid,* FROM '+table+' ORDER BY rowid'
        proof['tables'][name] = P.rows_hash(c.execute(query))
    return proof


def disk(c, path):
    path = Path(path)
    result = {key:c.execute('PRAGMA '+key).fetchone()[0]
              for key in ('page_size', 'page_count', 'freelist_count')}
    result['files'] = {str(p):dict(bytes=p.stat().st_size, allocated_bytes=p.stat().st_blocks*512)
                       for p in (path, Path(str(path)+'-wal'), Path(str(path)+'-shm')) if p.exists()}
    result['index'] = dict(zip(('pages','bytes','payload_bytes'), c.execute(
        'SELECT count(*),coalesce(sum(pgsize),0),coalesce(sum(payload),0) FROM dbstat WHERE name=?',
        (INDEX,)).fetchone()))
    return result


def io():
    return {k:int(v) for k,v in (line.split(':',1) for line in Path('/proc/self/io').read_text().splitlines())}


def delta(after, before):
    return {key:after[key]-before[key] for key in after}


class TempSampler:
    """Sample SQLite's open sort files, including unlinked etilqs files."""
    def __init__(self, database):
        self.database = database
        self.stop = threading.Event()
        self.peak_temp_bytes = self.peak_wal_bytes = self.samples = 0

    def sample(self):
        total = 0
        for fd in Path('/proc/self/fd').iterdir():
            try:
                target = os.readlink(fd)
                if 'etilqs_' in target:
                    total += fd.stat().st_size
            except OSError:
                pass
        wal = Path(str(self.database)+'-wal')
        self.peak_temp_bytes = max(self.peak_temp_bytes, total)
        try:
            self.peak_wal_bytes = max(self.peak_wal_bytes, wal.stat().st_size)
        except FileNotFoundError:
            pass
        self.samples += 1

    def loop(self):
        while not self.stop.wait(.02):
            self.sample()

    def __enter__(self):
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()
        self.sample()
        return self

    def __exit__(self, *args):
        self.stop.set()
        self.thread.join()
        self.sample()

    def result(self):
        return dict(sampled_temp_peak_bytes=self.peak_temp_bytes,
                    sampled_wal_peak_bytes=self.peak_wal_bytes, samples=self.samples,
                    interval_ms=20, note='Sampled open etilqs sort files; brief allocations can be missed.')


def evict(path):
    with Path(path).open('rb') as f:
        os.posix_fadvise(f.fileno(),0,0,os.POSIX_FADV_DONTNEED)


def clone(args):
    args.output.mkdir(parents=True, exist_ok=False)
    source = args.study/'text.db'
    before = B.identity(source)
    B.no_wal(source)
    prep = json.loads((args.study/'report.json').read_text())
    path = args.output/'text.db'
    start = time.perf_counter()
    digest = copy_exact_bounded(source, path)
    copied = time.perf_counter()-start
    if B.identity(source) != before or digest != prep['database']['sha256'] or B.digest(path) != digest:
        raise RuntimeError('Source or exact clone hash changed')
    with closing(connect(path)) as c:
        if c.execute('SELECT 1 FROM sqlite_schema WHERE name=?',(INDEX,)).fetchone():
            raise RuntimeError('Source already has the tested range index')
        proof = logical_proof(c)
        storage = disk(c,path)
        generation = c.execute("SELECT value FROM config WHERE key='generation'").fetchone()[0]
    evict(path)
    B.exclusive(args.output/'clone.json',dict(verified=True,
        source_database=dict(path=str(source),identity=before,sha256=digest),
        database=dict(path=str(path),identity=B.identity(path),sha256=digest),
        copy_seconds=copied, logical_proof=proof, generation=generation,
        storage=storage, resources=B.check_resources(), script_sha256=B.digest(__file__)))


def build(args):
    manifest = json.loads((args.output/'clone.json').read_text())
    path = args.output/'text.db'
    if not manifest['verified'] or B.identity(path) != manifest['database']['identity']:
        raise RuntimeError('Clone differs from the verified preparation')
    B.unchanged({manifest['source_database']['path']:manifest['source_database']['identity']})
    B.no_wal(path)
    evict(path)
    before = B.check_resources()
    started = time.perf_counter()
    index = B.TextIndex(path,cache_bytes=B.CACHE_BYTES,readers=4)
    opened = time.perf_counter()-started
    try:
        original_stats = index.stats()
        before_io = io()
        with TempSampler(path) as sampler:
            started = time.perf_counter()
            created = index.build_ordered_index()
            elapsed = time.perf_counter()-started
        after_commit_io = io()
        commit_resources = B.check_resources()
        wal_after_commit = Path(str(path)+'-wal').stat().st_size
        started = time.perf_counter()
        checkpoint = tuple(index._writer.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone())
        checkpoint_seconds = time.perf_counter()-started
        checkpoint_io = io()
        measured_resources = B.check_resources()
        if not created or checkpoint[0] or index.stats()['generation'] != original_stats['generation']:
            raise RuntimeError('Build was not a new successful generation-preserving index')
    finally:
        index.close()
    B.no_wal(path)
    with closing(connect(path)) as c:
        after = logical_proof(c)
        storage = disk(c,path)
        generation = c.execute("SELECT value FROM config WHERE key='generation'").fetchone()[0]
        schema = c.execute('SELECT sql FROM sqlite_schema WHERE name=?',(INDEX,)).fetchone()[0]
        quick = c.execute('PRAGMA quick_check').fetchall()
    if after != manifest['logical_proof'] or generation != manifest['generation'] or quick != [('ok',)]:
        raise RuntimeError('Range index altered logical data/schema or failed integrity check')
    B.exclusive(args.output/'build.json',dict(verified=True, logical_tables_unchanged=True,
        generation_unchanged=True, source_database=manifest['source_database'],
        database=dict(path=str(path),identity=B.identity(path),sha256=B.digest(path)),
        logical_proof=after, generation=generation, index_sql=schema,
        opening_seconds=opened, build_seconds=elapsed, checkpoint_seconds=checkpoint_seconds,
        build_io=delta(after_commit_io,before_io), checkpoint_io=delta(checkpoint_io,after_commit_io),
        wal_after_commit_bytes=wal_after_commit, temporary_files=sampler.result(),
        before=before, after_commit=commit_resources, after_checkpoint=measured_resources,
        storage_before=manifest['storage'], storage_after=storage,
        script_sha256=B.digest(__file__), notes=['Logical proof hashes every physical table including FTS shadows and BMW.',
        'Memory through after_checkpoint excludes subsequent logical proof and integrity scans.',
        'Index can reuse free pages: index bytes and file growth are different quantities.']))


def documents(source, count):
    # Actual corpus text; deterministic synthetic categories/date, one ordered
    # value per new document. This is a text-store write cost, not vector ingest.
    with closing(connect(source)) as c:
        cursor=c.execute('SELECT body FROM documents ORDER BY id LIMIT ?', (count,))
        for ordinal, (body,) in enumerate(cursor):
            doc_id=1_000_000+ordinal
            yield doc_id,body,dict(bench_group2='g'+str(ordinal%2),
                bench_group100='g'+str(ordinal%100),
                bench_published_at=1_577_836_800_000_000+(ordinal*7919%1_000_000)*60_000_000)


def mutate(args):
    report = args.output/(args.name+'.json')
    target = args.output/(args.name+'.db')
    if target.exists() or report.exists():
        raise FileExistsError(target)
    manifest = json.loads((args.output/'build.json').read_text())
    source = Path(manifest['source_database']['path'])
    expected = manifest['source_database'] if args.variant=='scan' else manifest['database']
    source_copy = Path(expected['path'])
    B.no_wal(source_copy)
    if B.identity(source_copy)!=expected['identity']:
        raise RuntimeError('Immutable input changed')
    copied=copy_exact_bounded(source_copy,target)
    if copied!=expected['sha256']:
        raise RuntimeError('Write benchmark copy differs')
    evict(target)
    inputs=list(documents(source,args.count))
    if len(inputs)!=args.count:
        raise RuntimeError('Incomplete bounded write workload')
    opened=time.perf_counter()
    index=B.TextIndex(target,cache_bytes=B.CACHE_BYTES,readers=4,
                      native_library=B.ROOT/'libfission_text_bmw.so')
    opening=time.perf_counter()-opened
    phases={}
    try:
        initial=index.stats()
        if initial['documents']!=1_000_000 or not initial['block_max_wand']:
            raise RuntimeError('Unexpected write input')
        for phase in ('append','update','delete'):
            before_io=io();before=B.check_resources();start=time.perf_counter()
            if phase=='append':
                count=index.upsert_batch(inputs)
            elif phase=='update':
                def changed():
                    for doc,body,original_meta in inputs[:512]:
                        meta=dict(original_meta)
                        meta['bench_published_at']+=1_000_000*60_000_000
                        yield doc,body,meta
                count=index.upsert_batch(changed())
            else:
                count=sum(index.delete(1_000_000+i) for i in range(256))
            seconds=time.perf_counter()-start
            phases[phase]=dict(count=count,seconds=seconds,per_second=count/seconds,
                io=delta(io(),before_io),before=before,after=B.check_resources(),
                wal_bytes=Path(str(target)+'-wal').stat().st_size)
        start=time.perf_counter()
        checkpoint=tuple(index._writer.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone())
        checkpoint_seconds=time.perf_counter()-start
        stats=index.stats()
        if checkpoint[0] or not stats['block_max_wand'] or stats['documents']!=1_000_000+args.count-256:
            raise RuntimeError('Write benchmark lost data or BMW coherence')
        with index._lease() as c:
            actual=P.rows_hash(c.execute('SELECT d.id,d.body,o.field,o.key FROM documents d '
                'JOIN ordered_values o ON o.doc_id=d.id WHERE d.id>=1000000 ORDER BY d.id,o.field'))
            def expected_rows():
                from fissiondb._ordered_meta import key
                for doc,body,original_meta in inputs:
                    meta=dict(original_meta)
                    if doc<1000256:continue
                    if doc<1000512:meta['bench_published_at']+=1_000_000*60_000_000
                    yield doc,body,'bench_published_at',key(meta['bench_published_at'],'timestamp')
            expected_hash=P.rows_hash(expected_rows())
            if actual!=expected_hash:
                raise RuntimeError('Append/update/delete date contents differ')
            storage=disk(c,target)
        measured_resources=B.check_resources()
        validation=[]
        for _,body,_ in inputs[256:264]:
            query=' '.join(re.findall(r'[^\W_]+',body)[:4])
            for where in (None, {'bench_published_at':{'gte':1_577_836_800_000_000+1_000_000*60_000_000}}):
                exact=index.search(query,where=where,top_k=20,backend='fts5')
                fast=index.search(query,where=where,top_k=20,backend='block-max-wand-native')
                if fast[:2]!=exact[:2]:
                    raise RuntimeError('Live BMW results diverge from exact FTS5 after writes')
                validation.append(dict(query=query,where=where,ids=fast[0],scores=fast[1]))
    finally:
        index.close()
    B.exclusive(report,dict(verified=True,variant=args.variant,source=expected,
        database=str(target),opening_seconds=opening,phases=phases,
        checkpoint_seconds=checkpoint_seconds,stats=stats,storage=storage,
        appended_rows=actual,resources=measured_resources,post_write_validation=validation,
        native_sha256=B.digest(B.ROOT/'libfission_text_bmw.so'),script_sha256=B.digest(__file__),
        note='Sequential text+metadata+BMW writes, not whole vector ingestion or concurrent-search throughput. '
             'The bounded actual-text input is prepared outside the write timer; its RAM is counted. '
             'Append/update are batched; each delete is its own durable transaction. '
             'Exact FTS5/native validation follows the measured write phases.'))


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('action',choices=('clone','build','mutate'))
    p.add_argument('--study',type=Path,default=Path('/home/chatelet/fission-hybrid-filters-1m-20261122'))
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--name');p.add_argument('--variant',choices=('scan','range'))
    p.add_argument('--count',type=int,default=4096)
    a=p.parse_args();a.output=a.output.resolve();a.study=a.study.resolve()
    if a.action=='mutate' and (not a.name or Path(a.name).name!=a.name or not a.variant or not 512<=a.count<=16384):
        p.error('Mutation needs a plain name, variant, count in512..16384')
    B.check_resources();os.sched_setaffinity(0,{17})
    try:
        globals()[a.action](a)
    except BaseException as error:
        if a.output.exists():
            B.exclusive(a.output/('failure-'+a.action+'-'+str(time.time_ns())+'.json'),
                        dict(error=repr(error),resources=B.resources()))
        raise


if __name__=='__main__':main()
