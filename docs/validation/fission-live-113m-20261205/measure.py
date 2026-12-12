"""Frozen-panel native 113M calibration; shared helpers for live validation.

Existing corpus and exact dense truth are read-only. Timed calls include filter
compilation and disk metadata; correctness/oracle checks are outside that timer.
"""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import resource
import statistics
import time

import numpy as np
from fissiondb import AnchorIndex

WORK = Path(__file__).resolve().parent
CONFIG = json.loads((WORK/'config.json').read_text())
RAW_CATEGORY = Path('/home/chatelet/fission-cascade-categories-113m-20261119/field-2.u32')
RAW_DATE = Path('/home/chatelet/fission-cascade-ranges-113m-20261122/published_at.i64')
RAW_VALID = RAW_DATE.with_name('published_at.valid8')


def write(path, value):
    temporary = path.with_suffix(path.suffix+'.tmp')
    with temporary.open('w') as stream:
        json.dump(value,stream,indent=2,allow_nan=False)
        stream.write('\n');stream.flush();os.fsync(stream.fileno())
    temporary.replace(path)


def memory():
    group = next(row.split(':',2)[2] for row in Path('/proc/self/cgroup').read_text().splitlines() if row.startswith('0:'))
    root = Path('/sys/fs/cgroup')/group.lstrip('/')
    result = {'rss_peak_bytes':resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024}
    for name in ('memory.max','memory.peak','memory.current','memory.swap.max','memory.swap.current'):
        raw = (root/name).read_text().strip()
        result[name] = int(raw) if raw != 'max' else raw
    result['memory.events'] = dict((k,int(v)) for k,v in (row.split() for row in (root/'memory.events').read_text().splitlines()))
    return result


def limits():
    m = memory()
    assert m['memory.max'] <= CONFIG['memory_max']
    assert m['memory.swap.max'] == m['memory.swap.current'] == 0
    assert all(m['memory.events'][k] == 0 for k in ('oom','oom_kill','oom_group_kill'))
    return m


def distribution(values):
    values = sorted(values)
    return {'count':len(values),'median_ms':statistics.median(values),
            'p95_ms':values[math.ceil(.95*len(values))-1],'max_ms':values[-1]}


def open_index():
    return AnchorIndex(CONFIG['index'],CONFIG['base'],residual_dir=CONFIG['residual'],
        live_dir=CONFIG['live'],ordered_fields=CONFIG['ordered_fields'],
        fission_cell_capacity=CONFIG['cell_capacity'],fission_max_cells=CONFIG['max_cells'],auto_pack_bytes=0)


def workload():
    with np.load(CONFIG['truth'],allow_pickle=False) as source:
        truth = {key:source[key] for key in source.files}
    cases = json.loads(Path(CONFIG['cases']).read_text())
    selected = cases['cases'][0]['queries']
    assert [row['query_id'] for row in selected] == list(truth['query_ids'])
    assert len(selected) == 80 and sum(truth['splits'] == 'validation') == 64
    return truth, selected


def matches(metadata, where):
    if metadata.get('bench_group2') != where['bench_group2']:
        return False
    value = metadata.get('published_at')
    return value is not None and where['published_at']['gte'] <= value < where['published_at']['lt']


class Sources:
    def __init__(self):
        self.base = os.open(CONFIG['base'],os.O_RDONLY)
        self.category = os.open(RAW_CATEGORY,os.O_RDONLY)
        self.date = os.open(RAW_DATE,os.O_RDONLY)
        self.valid = os.open(RAW_VALID,os.O_RDONLY)

    def vectors(self, first, count):
        raw = os.pread(self.base,count*CONFIG['dim']*2,8+first*CONFIG['dim']*2)
        assert len(raw) == count*CONFIG['dim']*2
        return np.frombuffer(raw,'<f2').reshape(count,CONFIG['dim']).astype(np.float32)

    def metadata(self, first, count=1):
        categories = np.frombuffer(os.pread(self.category,count*4,first*4),'<u4')
        dates = np.frombuffer(os.pread(self.date,count*8,first*8),'<i8')
        valid = np.frombuffer(os.pread(self.valid,count,first),'u1')
        assert len(categories) == len(dates) == len(valid) == count
        result = []
        for cat,date,present in zip(categories,dates,valid):
            assert int(cat) in (0,1)
            row = {'bench_group2':f'g{int(cat)}'}
            if present: row['published_at'] = int(date)
            result.append(row)
        return result

    def close(self):
        for fd in (self.base,self.category,self.date,self.valid): os.close(fd)


def call(query, vector, case, ordinal):
    started = time.perf_counter()
    ids,scores,stats = query.search(vector,where=case['where'])
    elapsed = (time.perf_counter()-started)*1000
    assert len(ids) == len(set(map(int,ids))) == 10
    assert np.isfinite(scores).all()
    assert all(a >= b for a,b in zip(scores,scores[1:]))
    return {'ordinal':int(ordinal),'query_id':case['query_id'],'predicate':case['id'],
            'total_ms':elapsed,'ids':list(map(int,ids)), 'scores':list(map(float,scores)), 'stats':stats}


def calibration():
    output = WORK/CONFIG.get('calibration_dir','calibration')
    output.mkdir(exist_ok=False)
    limits()
    truth,cases = workload()
    selected = np.flatnonzero(truth['splits'] == 'calibration')
    assert len(selected) == 16
    result = []
    sources = Sources()
    started = time.perf_counter()
    try:
        with open_index() as index, (output/'queries.jsonl').open('x') as raw:
            opening = time.perf_counter()-started
            assert index.count == CONFIG['corpus_count'] and not index.deleted_count
            for probes in CONFIG['initial_plan']['probe_grid']:
                for rerank in CONFIG['initial_plan']['rerank_grid']:
                    rows = []
                    with index.context(nprobe=probes,rerank=rerank,threads=1,memory_bytes=1_000_000_000) as query:
                        query.residual_io(direct=True)
                        for ordinal in selected:
                            row = call(query,truth['queries'][ordinal],cases[ordinal],ordinal)
                            assert row['stats']['snapshot']['filter_cardinality'] == int(truth['eligible_counts'][0,ordinal])
                            for doc in row['ids']:
                                assert matches(sources.metadata(doc)[0],cases[ordinal]['where'])
                            row.update(probes=probes,rerank=rerank)
                            row['recall10'] = len(set(row['ids']) & set(map(int,truth['ids'][0,ordinal,:10])))/10
                            raw.write(json.dumps(row,allow_nan=False)+'\n');raw.flush()
                            rows.append(row)
                    summary = {'probes':probes,'rerank':rerank,'recall10':statistics.mean(row['recall10'] for row in rows),
                               'latency':distribution([row['total_ms'] for row in rows])}
                    result.append(summary)
                    write(output/'progress.json',{'completed':result,'memory':limits()})
            final_stats = index.stats()
    finally:
        sources.close()
    quality = [row for row in result if row['recall10'] >= CONFIG['initial_plan']['target_dense_recall']]
    joint = [row for row in quality if row['latency']['p95_ms'] < 400]
    if joint or quality:
        chosen = min(joint or quality,key=lambda row:(row['latency']['median_ms'],row['probes'],row['rerank']))
    else:
        chosen = min(result,key=lambda row:(-row['recall10'],row['latency']['median_ms'],row['probes'],row['rerank']))
    report = {'status':'complete','phase':'calibration','corpus_count':CONFIG['corpus_count'],
              'opening_seconds':opening,'grid_results':result,'chosen_probes':chosen['probes'],'rerank':chosen['rerank'],
              'target_recall_met':bool(quality),'joint_targets_met':bool(joint),
              'selection':CONFIG['initial_plan']['calibration_selection'],
              'index':final_stats,'memory':limits(),'truth_sha256':hashlib.sha256(Path(CONFIG['truth']).read_bytes()).hexdigest()}
    write(output/'report.json',report)
    write(WORK/'choice-before-validation.json',report)
    print(json.dumps(report),flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('phase',choices=['calibration'])
    args = parser.parse_args()
    calibration()
