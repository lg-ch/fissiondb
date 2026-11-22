#!/usr/bin/env python3
"""Frozen real-query panel and exhaustive dense truth for an aligned subset.

Preparation only; GPU math is never included in CPU retrieval latency. The
reference metric matches the cascade's final scorer: dot(normalized q, raw f16).
"""
import os
os.environ.update(OMP_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1')
import argparse
import gzip
import hashlib
import json
from pathlib import Path
import random
import struct
import sys
import time

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / 'residual_cascade'))
from category_truth import CudaPedantic, merge_topk, exclusive_json, resources
from category_run import identity
from static_run import digest

SOURCE = Path('/root/mangrove-datasets/msmarco-e78737fe')
OLD = Path('/home/chatelet/fission-text-real-msmarco-20261025')


def select_query_ids(splits, historical_ids, seed, prior=None):
    """Select once, keeping prior calibration and excluding its held-out IDs."""
    excluded = set(historical_ids)
    rng = random.Random(seed)
    if prior is None:
        return {part: rng.sample(sorted(q for q, p in splits.items()
                                       if p == part and q not in excluded), count)
                for part, count in [('calibration', 16), ('validation', 64)]}
    rows = prior.get('queries')
    if (not isinstance(rows, list) or len(rows) != 80
            or any(not isinstance(row, dict) or not isinstance(row.get('id'), str)
                   or not row['id'] or row.get('split') not in ('calibration', 'validation')
                   for row in rows)
            or len({row['id'] for row in rows}) != 80):
        raise ValueError('Prior panel must contain 80 unique calibration/validation IDs')
    old = {part: [row['id'] for row in rows if row['split'] == part]
           for part in ('calibration', 'validation')}
    if len(old['calibration']) != 16 or len(old['validation']) != 64:
        raise ValueError('Prior panel must contain 16 calibration and 64 validation IDs')
    if any(splits.get(row['id']) != row['split'] for row in rows):
        raise ValueError('Prior panel no longer agrees with the published query split')
    if excluded.intersection(old['calibration']):
        raise ValueError('Prior calibration overlaps the historical pilot')
    excluded.update(row['id'] for row in rows)
    validation = rng.sample(sorted(q for q, part in splits.items()
                                  if part == 'validation' and q not in excluded), 64)
    return dict(calibration=old['calibration'], validation=validation)


def panel(output, seed=20261122, prior_panel=None, configuration=None):
    output = Path(output)
    preparation = json.loads((output/'report.json').read_text())
    if not preparation['verified_alignment'] or not preparation['source_unchanged']:
        raise ValueError('An aligned, verified private corpus is required')
    source, split_path = SOURCE/'queries_jsonl/queries.jsonl.gz', SOURCE/'query-split.json'
    splits = json.loads(split_path.read_text())
    old = json.loads((OLD/'manifest.json').read_text())
    exclude = {r['id'] for r in old['panel'] if 'id' in r}
    provenance = dict(source_sha256=digest(source), split_sha256=digest(split_path),
                      preparation_sha256=digest(output/'report.json'))
    if configuration is not None:
        configuration = Path(configuration).resolve(strict=True)
        configuration_hash = digest(configuration)
    prior, prior_hash = None, None
    if prior_panel is not None:
        prior_panel = Path(prior_panel).resolve(strict=True)
        prior_hash = digest(prior_panel)
        prior = json.loads(prior_panel.read_text())
        if (any(prior.get(key) != value for key, value in provenance.items())
                or prior.get('documents') != preparation['documents']):
            raise ValueError('Prior panel belongs to another query source, split or aligned corpus')
    chosen = select_query_ids(splits, exclude, seed, prior)
    wanted = {q for ids in chosen.values() for q in ids}
    found = {}
    with gzip.open(source, 'rt') as stream:
        for line in stream:
            r = json.loads(line); qid = str(r['_id'])
            if qid not in wanted: continue
            if qid in found: raise ValueError('Duplicate published query ID')
            emb = np.asarray(r['emb'], dtype='f4')
            if emb.shape != (1024,) or not np.isfinite(emb).all() or not 0 < np.linalg.norm(emb) < np.inf:
                raise ValueError('Invalid query vector')
            found[qid] = dict(id=qid, text=r['text'], emb=r['emb'],
                qrels={str(k): int(v) for k,v in r.get('qrels',{}).items()}, split=splits[qid])
    if set(found) != wanted: raise ValueError('Missing selected queries')
    rows = [found[q] for part in ('calibration','validation') for q in chosen[part]]
    judged = {doc for r in rows for doc in r['qrels']}; present = set()
    with gzip.open(output/'docids.jsonl.gz', 'rt') as stream:
        for line in stream:
            parent = json.loads(line)['docid'].split('#',1)[0]
            if parent in judged: present.add(parent)
    for r in rows:
        r['present_qrels'] = {doc: grade for doc,grade in r['qrels'].items() if doc in present}
    if prior is not None:
        old_calibration = [r for r in prior['queries'] if r['split'] == 'calibration']
        if rows[:16] != old_calibration:
            raise ValueError('Reused calibration rows differ from the frozen prior panel')
        if digest(prior_panel) != prior_hash or any(digest(path) != provenance[key] for path, key in
               ((source, 'source_sha256'), (split_path, 'split_sha256'),
                (output/'report.json', 'preparation_sha256'))):
            raise ValueError('Query source, split or aligned corpus changed while selecting panel')
    result = dict(seed=seed, queries=rows, excluded_historical_ids=sorted(exclude),
        **provenance, documents=preparation['documents'],
        notes=['16 calibration and 64 validation IDs selected before measuring, retaining the pre-existing split.',
               'No selection by lexical/vector scores or qrel coverage.',
               'Document-level qrels need parent deduplication; report coverage of the 1M subset.'])
    if prior is not None:
        result.update(prior_panel=str(prior_panel), prior_panel_sha256=prior_hash,
            calibration_reused=True, prior_calibration_ids=chosen['calibration'],
            excluded_prior_validation_ids=[r['id'] for r in prior['queries'] if r['split'] == 'validation'],
            validation_disjoint_from_prior=True)
        result['notes'].append('The exact 16 prior calibration rows are reused; all 64 prior validation IDs and historical pilot IDs are excluded from the new validation panel.')
    if configuration is not None:
        if digest(configuration) != configuration_hash:
            raise ValueError('Frozen configuration changed while selecting panel')
        result.update(configuration=str(configuration), configuration_sha256=configuration_hash)
    exclusive_json(output/'panel.json', result)
    print(json.dumps(dict(panel_queries=len(rows), validation=64,
        queries_with_positive_qrel_in_subset=sum(any(g>0 for g in r['present_qrels'].values()) for r in rows))))


def dense(output, block_rows=8192):
    output = Path(output)
    if (output/'dense-truth.npz').exists() or (output/'dense-truth.json').exists():
        raise FileExistsError('Dense truth already exists')
    data = json.loads((output/'panel.json').read_text()); rows=data['queries']
    base=output/'base.f16bin'; before=identity([base,output/'panel.json'])
    qraw=np.array([r['emb'] for r in rows],dtype='f4'); q=qraw/np.linalg.norm(qraw,axis=1,keepdims=True)
    with base.open('rb') as stream: n,d=struct.unpack('<II',stream.read(8))
    if n!=data['documents'] or d!=1024 or base.stat().st_size!=8+n*d*2:
        raise ValueError('Wrong aligned vector corpus')
    ids=np.full((len(q),100),0xffffffff,'u4'); scores=np.full(ids.shape,-np.inf,'f4')
    gpu=CudaPedantic(q,block_rows,d); began=time.perf_counter(); sha=hashlib.sha256(); error=0.
    try:
        with base.open('rb',buffering=0) as stream:
            sha.update(stream.read(8))
            for start in range(0,n,block_rows):
                count=min(block_rows,n-start); raw=stream.read(count*d*2)
                if len(raw)!=count*d*2: raise ValueError('Truncated base')
                sha.update(raw); x=np.frombuffer(raw,'<f2').reshape(count,d).astype('f4')
                if not np.isfinite(x).all(): raise ValueError('Nonfinite vector')
                values=gpu.score(x)
                if start==0 or start//block_rows%32==0:
                    q64=qraw[:8].astype('f8');q64/=np.linalg.norm(q64,axis=1,keepdims=True)
                    err=float(np.max(np.abs(values[:8,:128]-q64@x[:128].astype('f8').T)))
                    error=max(error,err)
                    if err>2e-6:raise RuntimeError('Reference precision check failed')
                new_ids=np.arange(start,start+count,dtype='u4')
                for qi in range(len(q)):
                    ids[qi],scores[qi]=merge_topk(ids[qi],scores[qi],new_ids,values[qi],100)
                if start//block_rows%32==0:
                    print(json.dumps(dict(rows=start+count,total=n)),flush=True)
                    os.posix_fadvise(stream.fileno(),0,0,os.POSIX_FADV_DONTNEED)
    finally: gpu.close()
    if identity([base,output/'panel.json'])!=before:raise RuntimeError('Truth source changed')
    with (output/'dense-truth.npz').open('xb') as f:
        np.savez(f,ids=ids,scores=scores,query_ids=np.array([r['id'] for r in rows]),queries=qraw)
    exclusive_json(output/'dense-truth.json',dict(rows=n,queries=len(q),top_k=100,
        seconds=time.perf_counter()-began,math='FP32 cuBLAS PEDANTIC; TF32 disabled',
        metric='dot(normalized query, stored float16 row); matches final cascade metric',
        max_error_vs_float64=error,source=before,source_unchanged=True,base_sha256=sha.hexdigest(),
        truth_sha256=digest(output/'dense-truth.npz'),panel_sha256=digest(output/'panel.json'),resources=resources()))


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('action',choices=['panel','dense'])
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--seed',type=int,default=20261122)
    p.add_argument('--prior-panel',type=Path)
    p.add_argument('--configuration',type=Path,help='Configuration frozen before selecting a new holdout')
    a=p.parse_args()
    if a.action=='panel':
        panel(a.output, seed=a.seed, prior_panel=a.prior_panel, configuration=a.configuration)
    else:
        if a.prior_panel is not None or a.configuration is not None:
            p.error('--prior-panel/--configuration apply only to panel selection')
        dense(a.output)
