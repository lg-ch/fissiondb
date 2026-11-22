"""Independent range oracle and synthetic field semantics; no large/GPU work."""
import hashlib
import importlib.util
import copy
import json
from pathlib import Path
import struct
import sys

import numpy as np
import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import range_study as study


def test_mapping_is_exact_and_independent_of_chunking():
    ids = np.arange(10000, dtype=np.uint64)
    a = study.transform_values(ids, ids % 10000, ids % 100)
    b = [study.transform_values(ids[s:e], ids[s:e] % 10000, ids[s:e] % 100)
         for s, e in [(0, 17), (17, 159), (159, 10000)]]
    assert all(np.array_equal(a[i], np.concatenate([x[i] for x in b])) for i in range(3))
    assert a[0][0] == study.EPOCH_US and a[0][-1] == study.EPOCH_US + 9999 * study.DAY_US
    assert a[2][0] == -12.5 and a[2][99] == 12.25
    assert 40 < int((a[1] == 0).sum()) < 160
    assert set(np.unique(a[1])) == {0, 1}


@pytest.mark.parametrize('condition,expected', [({'gt': 2}, [3]), ({'gte': 2}, [2, 3]),
    ({'lt': 2}, [0, 1]), ({'lte': 2}, [0, 1, 2]), ({'gt': 0, 'lt': 3}, [1, 2]),
    ({'gte': 1, 'lte': 2}, [1, 2]), ({'gte': 3, 'lt': 2}, [])])
def test_boundaries_and_missing(condition, expected):
    values = np.arange(4, dtype=np.int64)
    pred = {'categories': [], 'ranges': [{'field': 'published_at', 'condition': condition}]}
    mask = study.predicate_mask(pred, {'published_at': values}, {'published_at': np.ones(4, bool)})
    assert np.flatnonzero(mask).tolist() == expected
    mask = study.predicate_mask(pred, {'published_at': values}, {'published_at': np.array([1, 0, 1, 1], bool)})
    assert np.flatnonzero(mask).tolist() == [i for i in expected if i != 1]


def test_mixed_and_and_two_numeric_clauses():
    cols = {'published_at': np.arange(8, dtype='i8'), 'price': np.array([-1, 1] * 4, dtype='f8'),
            '2': np.array([0, 0, 1, 1] * 2, dtype='u4')}
    valid = {'published_at': np.ones(8, bool), 'price': np.ones(8, bool)}
    pred = dict(categories=[dict(field=2, values=[1])], ranges=[dict(field='published_at', condition={'gte': 2, 'lt': 7}),
        dict(field='price', condition={'lt': 0.0})])
    assert np.flatnonzero(study.predicate_mask(pred, cols, valid)).tolist() == [2, 6]


def test_case_design_and_strict_single_day():
    qids = np.array([0, 1, 600, 663], 'u4')
    a = study.make_cases(qids, [0, 1, 1, 0]); b = study.make_cases(qids, [0, 1, 1, 0])
    assert a == b and len(a) == 6
    assert {c['name'] for c in a} == set(study.CASE_NAMES)
    strict = next(c for c in a if c['name'] == 'date-strict')['predicates'][0]
    clause = strict['ranges'][0]['condition']; day = (clause['gt'] + clause['lt']) // 2
    values = np.array([clause['gt'], day, clause['lt']], dtype='i8')
    assert study.predicate_mask(strict, {'published_at': values}, {'published_at': np.ones(3, bool)}).tolist() == [False, True, False]
    mixed = next(c for c in a if c['name'] == 'category-date')
    assert [p['categories'][0]['values'][0] for p in mixed['predicates']] == [0, 1, 1, 0]


def test_exhaustive_oracle_matches_direct_cosine(tmp_path):
    rng = np.random.default_rng(42); n, d = 97, 12
    vectors = rng.normal(size=(n, d)).astype('<f2'); q = rng.normal(size=(3, d)).astype('f4')
    base = tmp_path / 'base.f16bin'; base.write_bytes(struct.pack('<II', n, d) + vectors.tobytes())
    dates = np.arange(n, dtype='<i8') + study.EPOCH_US
    prices = (np.arange(n) % 20 * .25 - 2.5).astype('<f8')
    valid = (np.arange(n) % 7 != 0).astype('u1'); category = (np.arange(n) % 2).astype('<u4')
    paths = [('published_at', '<i8', 'dates.i64', dates), ('price', '<f8', 'prices.f64', prices)]
    fields = []
    for name, dtype, filename, values in paths:
        path = tmp_path / filename; path.write_bytes(values.tobytes())
        fields.append(dict(name=name, dtype=dtype, path=filename, sha256=study.sha256(path), validity_path=None))
    valid_path = tmp_path / 'valid.u8'; valid_path.write_bytes(valid.tobytes())
    fields[0].update(validity_path=valid_path.name, validity_sha256=study.sha256(valid_path))
    category_path = tmp_path / 'category.u32'; category_path.write_bytes(category.tobytes())
    cat = dict(path=str(category_path), sha256=study.sha256(category_path))
    predicates = [dict(categories=[], ranges=[dict(field='published_at', condition={'gte': study.EPOCH_US + 25, 'lt': study.EPOCH_US + 70})]),
        dict(categories=[dict(field=2, values=[1])], ranges=[dict(field='price', condition={'lt': 0.0})]),
        dict(categories=[], ranges=[dict(field='published_at', condition={'gte': study.EPOCH_US}), dict(field='price', condition={'gte': -.5, 'lte': 1.0})])]
    cases = [dict(name=f'case{i}', predicates=[p] * len(q)) for i, p in enumerate(predicates)]
    ids, scores, counts, protocol = study.exhaustive(base, q, tmp_path, fields, cat, cases, backend='cpu', block_rows=17)
    x64 = vectors.astype('f8');x64 /= np.linalg.norm(x64, axis=1, keepdims=True)
    q64 = q.astype('f8');q64 /= np.linalg.norm(q64, axis=1, keepdims=True)
    # Deliberately spell predicates independently instead of reusing predicate_mask.
    masks = [(dates >= study.EPOCH_US + 25) & (dates < study.EPOCH_US + 70) & valid.astype(bool),
             (category == 1) & (prices < 0), valid.astype(bool) & (prices >= -.5) & (prices <= 1.0)]
    for ci, mask in enumerate(masks):
        chosen = np.flatnonzero(mask);all_scores = q64 @ x64.T
        for qi in range(len(q)):
            wanted = chosen[np.lexsort((chosen, -all_scores[qi, chosen]))[:10]]
            assert ids[ci, qi].tolist() == wanted.tolist()
            np.testing.assert_allclose(scores[ci, qi], all_scores[qi, wanted], rtol=0, atol=1e-15)
            assert counts[ci, qi] == len(chosen)
    assert protocol['rows'] == n and protocol['source_unchanged']


def test_invalid_case_selection_rejected():
    with pytest.raises(ValueError): study.make_cases([0], [0], ['not-a-case'])
    with pytest.raises(ValueError): study.make_cases([0], [], ['date-ge'])


def test_exhaustive_rejects_overflowed_query_norm_before_gpu_or_column_access(tmp_path):
    base = tmp_path / 'base.f16bin'
    base.write_bytes(struct.pack('<II', 1, 2) + np.ones(2, dtype='<f2').tobytes())
    with np.errstate(over='ignore'), pytest.raises(ValueError, match='query norm'):
        study.exhaustive(base, np.full((1, 2), 1e308), tmp_path, [], {},
                         [dict(predicates=[{}])], backend='cpu')


@pytest.mark.parametrize('fault', [None, 'peak', 'oom', 'oom-kill'])
def test_build_snapshots_reject_oom_and_limit_overshoot(monkeypatch, fault):
    sample = {'memory.max': '999997440', 'memory.peak': '999997440',
              'memory.events': 'oom 0\noom_kill 0'}
    if fault == 'peak': sample['memory.peak'] = '1000000000'
    elif fault == 'oom': sample['memory.events'] = 'oom 1\noom_kill 0'
    elif fault == 'oom-kill': sample['memory.events'] = 'oom 0\noom_kill 1'
    monkeypatch.setattr(study, 'cgroup_check', lambda: sample)
    if fault is None: assert study.strict_build_resources() is sample
    else:
        with pytest.raises(RuntimeError): study.strict_build_resources()


@pytest.fixture
def speed_reports(tmp_path):
    np.savez(tmp_path / 'truth.npz', ids=np.arange(10,dtype='u4').reshape(1,1,10),
             query_ids=np.array([600]), partitions=np.array(['validation']), match_counts=np.array([[100]]))
    for name, value in [('cases.json', {'cases': [{'name': 'date-ge'}]}), ('fields.json', {}), ('truth.json', {})]:
        (tmp_path / name).write_text(json.dumps(value))
    hashes = {n: study.sha256(tmp_path / n) for n in ('fields.json','cases.json','truth.json','truth.npz')}
    memory = dict(rss_bytes=200000000,maxrss_bytes=400000000,**{'memory.max':'999997440',
        'memory.peak':'410000000','memory.swap.max':'0','memory.events':'oom 0\noom_kill 0'})
    for mode in ('dense','paged'):
        row = dict(query=600,case='date-ge',split='validation',mode=mode,probes=3072,pool=4000,rerank=400,
            ids=list(range(10)),scores=[1-i/20 for i in range(10)],recall=1.0,global_match_count=100,
            ms=100 if mode=='dense' else 80,user_cpu_ms=40,system_cpu_ms=4,physical_read_bytes=10000,
            stats=dict(stage1_scored=100,stage2_scored=100,stage2_reads=2,stage2_bytes=8192,
                rerank_reads=100,rerank_bytes=409600,stage1_reads=2,stage1_bytes=8192 if mode=='dense' else 4096),
            categories=dict(matched_assignments=100))
        report=dict(configuration={k:row[k] for k in ('case','split','mode','probes','pool','rerank')},
            source={},raw_source={},columns_source={},source_unchanged=True,manifest_sha256=hashes,
            library_sha256='same',affinity=[17],environment={'OMP_NUM_THREADS':'1'},
            prefix_pages_sha256='samepages' if mode=='paged' else None,
            **{k:memory for k in ('before_open','after_open','after_query','after_close')})
        report['configuration'].update(cpu=17,count=1,order_seed=221126)
        (tmp_path / (mode+'.json')).write_text(json.dumps(report))
        (tmp_path / (mode+'.jsonl')).write_text(json.dumps(row)+'\n')
    return tmp_path


def test_dense_paged_verifier_accepts_only_prefix_io_change(speed_reports):
    result=study.summarize(speed_reports,['dense','paged'])
    assert result['verified'] and result['comparisons']==1
    assert result['results'][1]['median_reduction_percent']==pytest.approx(20)


@pytest.mark.parametrize('fault',['score','candidate','suffix','recall','memory','cpu','pagehash'])
def test_dense_paged_verifier_rejects_changes(speed_reports,fault):
    path=speed_reports/'paged.jsonl'; row=json.loads(path.read_text())
    report_path=speed_reports/'paged.json';report=json.loads(report_path.read_text())
    if fault=='score': row['scores'][0]+=.01
    elif fault=='candidate': row['stats']['stage2_scored']+=1
    elif fault=='suffix': row['stats']['stage2_bytes']+=4096
    elif fault=='recall': row['recall']=.9
    elif fault=='memory': report['after_close']['memory.events']='oom 1\noom_kill 0'
    elif fault=='cpu': report['configuration']['cpu']=18; report['affinity']=[18]
    else: report['prefix_pages_sha256']=None
    path.write_text(json.dumps(row)+'\n');report_path.write_text(json.dumps(report))
    assert not study.summarize(speed_reports,['dense','paged'])['verified']
