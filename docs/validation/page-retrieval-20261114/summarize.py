#!/usr/bin/env python3
"""Recompute confirmation metrics from the archived, immutable JSONL files."""
import gzip,json
from pathlib import Path
import numpy as np
ROOT=Path(__file__).resolve().parent

def rows(name):
    with gzip.open(ROOT/(name+'.jsonl.gz'),'rt') as f:return [json.loads(l) for l in f]

def metrics(rs):
    return {'searches':len(rs),'queries':len({r['query'] for r in rs}),
        'recall':float(np.mean([r['recall'] for r in rs])),
        'p50_ms':float(np.median([r['ms'] for r in rs])),
        'p95_ms':float(np.percentile([r['ms'] for r in rs],95)),
        'mean_physical_read_bytes':float(np.mean([r['physical_read_bytes'] for r in rs])),
        'mean_stats':{k:float(np.mean([r['stats'][k] for r in rs])) for k in rs[0]['stats']}}

def main():
    refs=[rows('confirm-reference-'+x) for x in ('a','b')]
    cs=[rows('confirm-cascade-'+x) for x in ('a','b')]
    baseline={r['query']:r for r in refs[0]}
    assert len(baseline)==512 and set(baseline)==set(range(512))
    assert all(r['ids']==baseline[r['query']]['ids'] and r['scores']==baseline[r['query']]['scores'] for r in refs[1])
    report={'primary_pool':4000,'secondary_pool':8000,'baseline_repeats_identical':True,'splits':{}}
    for split,lo,hi in [('all',0,512),('development',0,64),('heldout',64,512)]:
        b=[r for group in refs for r in group if lo<=r['query']<hi]; bm=metrics(b);out={'reference':bm,'cascade':{}}
        for pool in (4000,8000):
            r=[r for group in cs for r in group if r['pool']==pool and lo<=r['query']<hi];m=metrics(r)
            first={x['query']:x for x in cs[0] if x['pool']==pool and lo<=x['query']<hi}
            assert all(x['ids']==first[x['query']]['ids'] and x['scores']==first[x['query']]['scores'] for x in cs[1] if x['pool']==pool and lo<=x['query']<hi)
            assert all(x['reference_comparison']['same_scanned_assignments'] for x in r)
            changed=[x['query'] for x in first.values() if set(x['ids'])!=set(baseline[x['query']]['ids'])]
            losses=[x['query'] for x in first.values() if x['recall']<baseline[x['query']]['recall']]
            gains=[x['query'] for x in first.values() if x['recall']>baseline[x['query']]['recall']]
            order_only=[x['query'] for x in first.values() if set(x['ids'])==set(baseline[x['query']]['ids']) and x['ids']!=baseline[x['query']]['ids']]
            m.update(p50_reduction=1-m['p50_ms']/bm['p50_ms'],speedup=bm['p50_ms']/m['p50_ms'],
                     byte_reduction=1-m['mean_physical_read_bytes']/bm['mean_physical_read_bytes'],
                     changed_id_set_queries=changed,recall_loss_queries=losses,recall_gain_queries=gains,
                     order_only_queries=order_only,recall_delta=m['recall']-bm['recall'],repeats_identical=True)
            out['cascade'][str(pool)]=m
        report['splits'][split]=out
    report['passes']={}
    for mode in ('reference','cascade'):
        for rep in ('a','b'):
            name='confirm-'+mode+'-'+rep;j=json.loads((ROOT/(name+'.json')).read_text())
            report['passes'][name]={'opening_seconds':j['opening_seconds'],'before_open':j['before_open'],'after_open':j['after_open'],'resources_by_pool':{str(s['pool']):s['resources'] for s in j['results']},'library_sha256':j['library_sha256'],'results':[{k:v for k,v in s.items() if k!='resources'} for s in j['results']]}
    (ROOT/'confirmation-summary.json').write_text(json.dumps(report,indent=2)+'\n')
    for split in ('all','heldout'):
        s=report['splits'][split]; print(split,'reference',{k:s['reference'][k] for k in ('recall','p50_ms','p95_ms','mean_physical_read_bytes')})
        for p,m in s['cascade'].items():print(split,p,{k:m[k] for k in ('recall','p50_ms','p95_ms','p50_reduction','byte_reduction','changed_id_set_queries','recall_loss_queries','order_only_queries')})
if __name__=='__main__':main()
