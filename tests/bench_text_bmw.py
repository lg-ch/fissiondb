"""Paired FTS5/BMW comparison on a private copy of the 300k text prefix."""
import argparse
import hashlib
import json
from pathlib import Path
import random
import resource
import sqlite3
import statistics
import time

from fissiondb import TextIndex

p=argparse.ArgumentParser()
p.add_argument('--source',type=Path,required=True)
p.add_argument('--output',type=Path,required=True)
p.add_argument('--rows',type=int,default=300000)
p.add_argument('--repeats',type=int,default=16)
p.add_argument('--reuse-projection',action='store_true')
a=p.parse_args()
a.output.mkdir(parents=True,exist_ok=False)
cg=Path('/sys/fs/cgroup')/Path('/proc/self/cgroup').read_text().strip().split('::')[-1].lstrip('/')
assert (cg/'memory.max').read_text().strip()=='134217728'
assert (cg/'memory.swap.max').read_text().strip()=='0'
records=[]

def resources():
    return dict(max_rss_bytes=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024,
                **{key:(cg/key).read_text().strip() for key in ('memory.current','memory.peak','memory.max','memory.swap.max','memory.events')})

def emit(stage,**values):
    row=dict(stage=stage,resources=resources(),**values)
    records.append(row)
    print(json.dumps(row),flush=True)
    (a.output/'progress.json').write_text(json.dumps(records,indent=2))

def reads():
    return int(next(row.split(':')[1] for row in Path('/proc/self/io').read_text().splitlines() if row.startswith('read_bytes:')))

def timed(t,query,backend,where=None):
    before=reads();began=time.perf_counter()
    ids,scores,stats=t.search(query,where=where,backend=backend)
    return dict(ms=(time.perf_counter()-began)*1000,physical_read_bytes=reads()-before,
                ids=ids,scores=scores,stats=stats)

emit('start',protocol='Same synthetic text prefix; no vector search; 32MiB total SQLite cache; four reader connections; single search caller; warm/mixed caches without eviction; paired alternating order; total-memory cgroup 128MiB/no swap.')
source=sqlite3.connect(a.source.resolve().as_uri()+'?mode=ro',uri=True)
destination=sqlite3.connect(a.output/'text.db')
source.backup(destination,pages=128)
source.close();destination.close()
with TextIndex(a.output/'text.db',cache_bytes=32*1024**2,readers=4) as t:
    with t._lease(True) as c:
        c.execute('BEGIN IMMEDIATE')
        changed=c.execute('DELETE FROM documents WHERE id>=?',(a.rows,)).rowcount
        if changed:
            t._commit(c)
        else:
            c.execute('ROLLBACK')
        assert c.execute('SELECT count(*),min(id),max(id) FROM documents').fetchone()==(a.rows,0,a.rows-1)
        for doc in (0,17,a.rows-1):
            expected=' '.join(['common','marker'+str(doc%1000)]+['term'+str((doc*31+j*137)%8192) for j in range(78)])
            assert c.execute('SELECT body FROM documents WHERE id=?',(doc,)).fetchone()[0]==expected
    t.checkpoint()
    before_size=t.stats()['disk_bytes']
    emit('copied',rows=a.rows,disk_bytes=before_size)
    before=[timed(t,'common','fts5') for _ in range(a.repeats)]
    emit('baseline_before_build',median_ms=statistics.median(x['ms'] for x in before),max_ms=max(x['ms'] for x in before))
    build=t.stats()['block_max_projection'] if a.reuse_projection else t.rebuild_block_max(progress=lambda progress:emit('building',**progress))
    assert t.stats()['block_max_wand']
    assert build['documents']==a.rows and build['tokens']==a.rows*80
    t.checkpoint()
    emit('built',projection=build,reused_projection=a.reuse_projection,stats=t.stats(),additional_logical_bytes=t.stats()['disk_bytes']-before_size)
    panel=[('common',None),('marker17',None),
           ('term731',{'category':'group1','year':('range',2005,2015)}),
           ('common marker17',None),('common term731',None),
           ('common',{'category':'group1','year':('range',2005,2015)})]
    rows=[]
    for query,where in panel:
        for repeat in range(a.repeats):
            pair={}
            order=['fts5','block-max-wand','auto']
            order=order[repeat%3:]+order[:repeat%3]
            if repeat%2:
                order.reverse()
            for backend in order:
                pair[backend]=timed(t,query,backend,where)
                if backend!='auto':
                    assert pair[backend]['stats']['backend']==('sqlite-fts5-bm25' if backend=='fts5' else backend)
                rows.append(dict(query=query,where=where,repeat=repeat,backend=backend,**pair[backend]))
            assert pair['fts5']['ids']==pair['block-max-wand']['ids'], (query,where,pair)
            assert pair['fts5']['scores']==pair['block-max-wand']['scores'], (query,where,pair)
            assert pair['fts5']['ids']==pair['auto']['ids'] and pair['fts5']['scores']==pair['auto']['scores']
        summaries={}
        for backend in ('fts5','block-max-wand','auto'):
            selected=[r for r in rows if r['query']==query and r['where']==where and r['backend']==backend]
            ordered=sorted(r['ms'] for r in selected)
            summaries[backend]=dict(selected_backend=selected[0]['stats']['backend'],median_ms=statistics.median(ordered),p95_ms=ordered[int(.95*(len(ordered)-1))],max_ms=max(ordered),
                mean_physical_read_bytes=statistics.mean(r['physical_read_bytes'] for r in selected),
                mean_blocks_decoded=statistics.mean(r['stats'].get('blocks_decoded',0) for r in selected),
                mean_candidates_scored=statistics.mean(r['stats'].get('candidates_scored',0) for r in selected),
                mean_posting_bytes=statistics.mean(r['stats'].get('posting_bytes',0) for r in selected))
        emit('comparison',query=query,where=where,identical_ids_and_scores=True,results=summaries,
             speedup=summaries['fts5']['median_ms']/summaries['block-max-wand']['median_ms'])
    # Additional held-out terms/filters: correctness, not a latency-tuned panel.
    rng=random.Random(9037)
    for i in range(40):
        query='common term'+str(rng.randrange(8192)) if i%2 else 'term'+str(rng.randrange(8192))+' marker'+str(rng.randrange(1000))
        where={'category':'group'+str(i%20)} if i%3==0 else None
        left=t.search(query,where=where,backend='fts5')
        right=t.search(query,where=where,backend='block-max-wand')
        assert left[:2]==right[:2], (query,where,left,right)
    emit('validation',extra_queries=40,identical_ids_and_scores=True)
    (a.output/'query-rows.json').write_text(json.dumps(rows,indent=2))
    final=t.stats()
emit('complete',stats=final,closed_database_bytes=(a.output/'text.db').stat().st_size,source_sha256={str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in
     [Path('scripts/fissiondb/text.py'),Path('scripts/fissiondb/_text_bmw.py'),Path('tests/bench_text_bmw.py')]})
(a.output/'report.json').write_text(json.dumps(records,indent=2))
