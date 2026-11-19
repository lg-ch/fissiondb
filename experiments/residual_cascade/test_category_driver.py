"""Fail-closed benchmark aggregation checks, with no native or dataset IO."""
import copy
import importlib.util
import json
from pathlib import Path

import numpy as np
import pytest

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location('category_summary_under_test', HERE / 'category_summary.py')
SUMMARY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SUMMARY)


def write_json(path, value):
    path.write_text(json.dumps(value))


@pytest.fixture
def panel(tmp_path):
    truth, cases = tmp_path / 'truth.npz', tmp_path / 'cases.json'
    ids = np.asarray([np.arange(10) + i * 20 for i in range(3)], dtype=np.uint32)
    np.savez(truth, query_ids=np.array([10, 20, 30]), partitions=np.array(['validation', 'validation', 'calibration']),
             ids=ids[None, ...], unfiltered_ids=ids)
    write_json(cases, {'cases': [{'name': 'eq-2', 'fields': [2]}]})
    write_json(tmp_path / 'fields.json', {'fields': [{'cardinality': 2, 'path': 'field-2.u32'}]})
    resources = dict(rss_bytes=300_000_000, maxrss_bytes=520_000_000,
                     **{'memory.current': '350000000', 'memory.peak': '550000000',
                        'memory.max': '999997440', 'memory.swap.max': '0',
                        'memory.events': 'oom 0\noom_kill 0\nmax 0'})
    reports, rows = {}, {}
    for name, legacy in [('old', True), ('new', False)]:
        config = dict(cpu=17, count=2, split='validation', cases=['unfiltered'],
                      probes=1536, pool=4000, rerank=400, legacy=legacy)
        reports[name] = dict(configuration=config, source={'base': {'size': 100}}, source_unchanged=True,
                             library_sha256='old-binary' if legacy else 'new-binary',
                             truth_sha256=SUMMARY.digest(truth), cases_sha256=SUMMARY.digest(cases),
                             fields_sha256=SUMMARY.digest(tmp_path / 'fields.json'),
                             affinity=[17], before_open=resources, after_open=resources,
                             after_close=resources, results=[dict(case='unfiltered', resources=resources)])
        rows[name] = [dict(case='unfiltered', query=qid, split='validation', probes=1536, pool=4000,
                           rerank=400, legacy=legacy, ids=ids[qi].tolist(),
                           scores=np.linspace(1, 0.1, 10).tolist(), recall=1.0, ms=40.0 + qi,
                           physical_read_bytes=1000,
                           stats=dict(stage1_scored=100, stage1_reads=2, stage1_bytes=1000,
                                      stage2_scored=20, stage2_bytes=500, rerank_reads=10),
                           categories=dict(matched_assignments=0, decoded_assignments=0))
                      for qi, qid in enumerate((10, 20))]

    def run(names=('old', 'new'), require_legacy=True):
        for name in names:
            write_json(tmp_path / (name + '.json'), reports[name])
            (tmp_path / (name + '.jsonl')).write_text(''.join(json.dumps(row) + '\n' for row in rows[name]))
        return SUMMARY.summarize(tmp_path, list(names), truth, cases, require_legacy=require_legacy)
    return reports, rows, run, truth, cases


def test_complete_control_panel_is_verified(panel):
    result = panel[2]()
    assert result['verified']
    assert result['legacy_comparisons'] == 2
    assert result['legacy_control_status'] == 'verified'
    assert result['searches'] == 4


def test_pilot_explicitly_does_not_claim_legacy_verification(panel):
    result = panel[2](names=('new',), require_legacy=False)
    assert result['verified']
    assert result['legacy_comparisons'] == 0
    assert result['legacy_control_status'] == 'not_measured'
    assert not panel[2](names=('new',), require_legacy=True)['verified']


@pytest.mark.parametrize('fault', ['missing', 'duplicate', 'wrong-case', 'wrong-query', 'row-config',
                                  'rerank-control', 'truth-hash', 'cases-hash', 'fields-hash',
                                  'nan-score', 'nan-time', 'oom', 'swap', 'memory', 'changed-output'])
def test_corrupted_or_incomparable_reports_fail_closed(panel, fault):
    reports, rows, run, _, _ = panel
    if fault == 'missing':
        rows['new'].pop()
    elif fault == 'duplicate':
        rows['new'][1] = copy.deepcopy(rows['new'][0])
    elif fault == 'wrong-case':
        reports['new']['configuration']['cases'] = ['eq-2']
    elif fault == 'wrong-query':
        rows['new'][1].update(query=30, split='calibration')
    elif fault == 'row-config':
        rows['new'][0]['pool'] = 8000
    elif fault == 'rerank-control':
        reports['new']['configuration']['rerank'] = 800
        for row in rows['new']:
            row['rerank'] = 800
    elif fault in ('truth-hash', 'cases-hash', 'fields-hash'):
        reports['new'][fault.split('-')[0] + '_sha256'] = 'wrong'
    elif fault == 'nan-score':
        rows['new'][0]['scores'][0] = float('nan')
    elif fault == 'nan-time':
        rows['new'][0]['ms'] = float('nan')
    elif fault == 'oom':
        reports['new']['after_close']['memory.events'] = 'oom 1\noom_kill 1'
    elif fault == 'swap':
        reports['new']['after_close']['memory.swap.max'] = '1'
    elif fault == 'memory':
        reports['new']['after_close']['memory.max'] = '2000000000'
    elif fault == 'changed-output':
        rows['new'][0]['ids'][0] = 11
        rows['new'][0]['recall'] = 0.9
    result = run()
    assert not result['verified'], result
    assert result['failures']


def test_extra_gt_neighbours_are_not_counted_as_top_ten(panel):
    reports, rows, run, truth, _ = panel
    with np.load(truth) as z:
        data = {k: z[k] for k in z.files}
    data['unfiltered_ids'] = np.concatenate([data['unfiltered_ids'], np.full((3, 1), 99, dtype=np.uint32)], axis=1)
    np.savez(truth, **data)
    for name in ('old', 'new'):
        reports[name]['truth_sha256'] = SUMMARY.digest(truth)
        rows[name][0]['ids'][0] = 99
        rows[name][0]['recall'] = 0.9
    assert run()['verified']


def test_field_memory_is_reported_for_its_own_case(panel):
    reports, rows, run, _, _ = panel
    report = reports['new']
    report['configuration']['cases'].append('eq-2')
    resource = copy.deepcopy(report['results'][0]['resources'])
    resource['rss_bytes'] = 600_000_000
    resource['memory.current'] = '650000000'
    report['results'].append(dict(case='eq-2', resources=resource))
    for row in list(rows['new']):
        new = copy.deepcopy(row)
        new['case'] = 'eq-2'
        new['categories'] = dict(matched_assignments=100, decoded_assignments=100)
        rows['new'].append(new)
    result = run()
    assert result['verified']
    by_case = {r['case']: r for r in result['results'] if not r['legacy']}
    assert by_case['unfiltered']['rss_query_end_max'] == 300_000_000
    assert by_case['eq-2']['rss_query_end_max'] == 600_000_000


def test_repeated_binary_changes_are_not_silently_combined(panel):
    reports, rows, run, _, _ = panel
    reports['new2'] = copy.deepcopy(reports['new'])
    reports['new2']['library_sha256'] = 'different-new-binary'
    rows['new2'] = copy.deepcopy(rows['new'])
    assert not run(names=('old', 'new', 'new2'))['verified']
