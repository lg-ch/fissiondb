#!/usr/bin/env python3
"""Recompute the second cascade study from archived per-query measurements."""
from pathlib import Path
import json,gzip
import numpy as np
ROOT=Path(__file__).resolve().parent

def read(name):
 with gzip.open(ROOT/(name+'.jsonl.gz'),'rt') as f:return [json.loads(l) for l in f]
def stat(rows):
 return dict(searches=len(rows),queries=len({r['query'] for r in rows}),recall=float(np.mean([r['recall'] for r in rows])),p50_ms=float(np.median([r['ms'] for r in rows])),p95_ms=float(np.percentile([r['ms'] for r in rows],95)),physical_bytes=float(np.mean([r['physical_read_bytes'] for r in rows])),stats={k:float(np.mean([r['stats'][k] for r in rows])) for k in rows[0]['stats']})
def main():
 plan=json.loads((ROOT/'confirm-plan.json').read_text())
 library_keys={'native':'512','old256':'old256','io256':'optimized256','fresh256':'optimized256','bits384':'384','bits512':'512'}
 groups={m:[read(f'deep-{m}-{rep}') for rep in ('a','b')] for m in ('native','old256','io256','fresh256','bits384','bits512')}
 refs={r['query']:r for r in groups['native'][0]}
 assert set(refs)==set(range(512))
 result={'splits':{},'checks':{},'passes':{}}
 for mode,passes in groups.items():
  pools={'native':{None},'old256':{8000},'io256':{8000},'fresh256':{4000,8000},'bits384':{3200},'bits512':{800}}[mode]
  expected={(q,pool) for q in range(512) for pool in pools}
  for p in passes:
   assert len(p)==len(expected) and {(r['query'],r['pool']) for r in p}==expected
  first={(r['query'],r['pool']):r for r in passes[0]}
  assert all((r['query'],r['pool']) in first and r['ids']==first[(r['query'],r['pool'])]['ids'] and r['scores']==first[(r['query'],r['pool'])]['scores'] for r in passes[1])
  result['checks'][mode]={'repeat_identity':True}
  for rep in ('a','b'):
   name=f'deep-{mode}-{rep}';j=json.loads((ROOT/(name+'.json')).read_text());result['passes'][name]={'opening_seconds':j['opening_seconds'],'library_sha256':j['library_sha256'],'results':j['results'],'before_open':j['before_open'],'after_open':j['after_open'],'after_close':j['after_close']}
   assert j['library_sha256']==plan['library_hashes'][library_keys[mode]]
   for row in j['results']:
    res=row['resources'];events=dict(l.split() for l in res['memory.events'].splitlines());assert events['oom']=='0' and events['oom_kill']=='0';assert res['memory.max']=='1073741824' and res['memory.swap.max']=='0'
 for split,lo,hi in [('all',0,512),('development',0,64),('revalidation',64,512)]:
  output={}
  for mode,passes in groups.items():
   for pool in sorted({r['pool'] for r in passes[0]},key=lambda x:x or 0):
    rr=[r for p in passes for r in p if lo<=r['query']<hi and r['pool']==pool];m=stat(rr);one=[r for r in passes[0] if lo<=r['query']<hi and r['pool']==pool]
    m['changed_sets']=[r['query'] for r in one if set(r['ids'])!=set(refs[r['query']]['ids'])]
    m['recall_losses']=[r['query'] for r in one if r['recall']<refs[r['query']]['recall']]
    m['recall_gains']=[r['query'] for r in one if r['recall']>refs[r['query']]['recall']]
    if mode!='native':assert all(r['stats']['stage1_scored']==refs[r['query']]['stats']['scored'] for r in rr)
    output[f'{mode}/{pool}']=m
  result['splits'][split]=output
 old={(r['query'],r['pool']):r for r in groups['old256'][0]}
 for mode in ('io256','fresh256'):
  for r in groups[mode][0]:
   if r['pool']!=8000:continue
   b=old[(r['query'],r['pool'])]
   assert r['ids']==b['ids'] and r['scores']==b['scores']
   assert r['stats']['stage2_bytes']==b['stats']['stage2_bytes'] and r['stats']['stage2_scored']==b['stats']['stage2_scored']
   assert r['physical_read_bytes']==b['physical_read_bytes']
 result['checks']['io_preserves_ids_scores_candidates_and_submitted_bytes']=True
 for p in groups['bits512']:
  for r in p:
   b=refs[r['query']]
   assert dict(zip(r['ids'],r['scores']))==dict(zip(b['ids'],b['scores']))
 result['checks']['full512_preserves_native_id_sets_and_per_id_scores']=True
 result['checks']['libraries_match_frozen_plan']=True
 (ROOT/'summary.json').write_text(json.dumps(result,indent=2)+'\n')
 for split in ('all','revalidation'):
  for label,v in result['splits'][split].items():print(split,label,{k:v[k] for k in ('recall','p50_ms','p95_ms','physical_bytes')},'changed_sets',len(v['changed_sets']))
if __name__=='__main__':main()
