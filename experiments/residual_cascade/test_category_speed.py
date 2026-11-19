"""Speed reports must fail closed on changed results or mismatched protocols."""
import copy
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import numpy as np
import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import category_speed as speed


def write(path, value):
    path.write_text(json.dumps(value))


@pytest.fixture
def study(tmp_path):
    source, output = tmp_path / 'source', tmp_path / 'output'
    source.mkdir(); output.mkdir()
    np.savez(source / 'truth.npz', query_ids=np.array([50, 51]),
             partitions=np.array(['validation', 'validation']),
             unfiltered_ids=np.tile(np.arange(10), (2, 1)),
             ids=np.tile(np.arange(10), (1, 2, 1)))
    write(source / 'cases.json', {'cases': [{'name': 'eq-2', 'fields': [2]}]})
    write(source / 'fields.json', {'fields': [{'cardinality': 2}]})
    write(source / 'truth.json', {'protocol': 'fixture'})
    hashes = {n: speed.digest(source / n) for n in ('truth.npz', 'cases.json', 'fields.json', 'truth.json')}
    memory = {'memory.max': '999997440', 'memory.peak': '400000000',
              'memory.swap.max': '0', 'memory.current': '300000000',
              'memory.events': 'oom 0\noom_kill 0', 'rss_bytes': 310000000,
              'maxrss_bytes': 500000000}
    base_report = dict(source={'a': 1}, metadata_source={'b': 2}, manifest_sha256=hashes,
                       source_unchanged=True, metadata_source_unchanged=True,
                       affinity=[17], before_open=memory, after_open=memory,
                       after_query=memory, after_close=memory)
    rows = [dict(query=q, case='eq-2', split='validation', probes=3072, pool=4000,
                 rerank=400, ids=list(range(10)), scores=[1 - i / 20 for i in range(10)],
                 recall=1.0, ms=100.0, user_cpu_ms=30, system_cpu_ms=2,
                 physical_read_bytes=100000000,
                 stats=dict(stage1_scored=100, stage2_scored=50, rerank_reads=10,
                            stage1_reads=4, stage1_bytes=16384, stage2_reads=3,
                            stage2_bytes=12288, rerank_bytes=40960),
                 categories={'matched_assignments': 100}, profile=None) for q in (50, 51)]
    for name, variant in [('old-a', 'baseline'), ('old-b', 'baseline'), ('new-a', 'optimized'), ('new-b', 'optimized')]:
        report = copy.deepcopy(base_report)
        report['library_sha256'] = variant
        report['configuration'] = dict(case='eq-2', variant=variant, cpu=17,
            split='validation', count=2, probes=3072, pool=4000, rerank=400,
            metadata_scalar=False, metadata_io='buffered', profile_required=False,
            prefix_pages=None)
        measured = [dict(row, variant=variant, ms=80 if variant == 'optimized' else 100) for row in rows]
        write(output / (name + '.json'), report)
        (output / (name + '.jsonl')).write_text(''.join(json.dumps(row) + '\n' for row in measured))
    return source, output, ['old-a', 'new-a', 'new-b', 'old-b']


def result(study):
    source, output, names = study
    return speed.summarize(output, names, source)


def edit_rows(study, mutate, name='new-a'):
    path = study[1] / (name + '.jsonl')
    rows = speed.rows_from(path)
    mutate(rows)
    path.write_text(''.join(json.dumps(row) + '\n' for row in rows))


def edit_report(study, mutate, name='new-a'):
    path = study[1] / (name + '.json')
    report = json.loads(path.read_text())
    mutate(report)
    write(path, report)


def test_lossless_comparison_and_relative_gain(study):
    r = result(study)
    assert r['verified'] and r['comparisons'] == 4 and r['searches'] == 8
    new = next(row for row in r['results'] if row['variant'] == 'optimized')
    assert new['p50_ms'] == 80
    assert new['median_reduction_percent'] == pytest.approx(20)


@pytest.mark.parametrize('fault', ['score', 'candidate', 'io', 'negative-cpu', 'recall', 'parameter', 'duplicate', 'incomplete'])
def test_bad_rows_rejected(study, fault):
    def mutate(rows):
        if fault == 'score': rows[0]['scores'][1] += .01
        elif fault == 'candidate': rows[0]['stats']['stage2_scored'] += 1
        elif fault == 'io': rows[0]['stats']['stage1_bytes'] += 4096
        elif fault == 'negative-cpu': rows[0]['system_cpu_ms'] = -1
        elif fault == 'recall': rows[0]['recall'] = .9
        elif fault == 'parameter': rows[0]['probes'] = 1536
        elif fault == 'duplicate': rows[1]['query'] = rows[0]['query']
        elif fault == 'incomplete': rows.pop()
    edit_rows(study, mutate)
    assert not result(study)['verified']


@pytest.mark.parametrize('fault', ['hash', 'metadata', 'memory', 'oom', 'affinity', 'binary'])
def test_bad_protocol_rejected(study, fault):
    def mutate(r):
        if fault == 'hash': r['manifest_sha256']['truth.npz'] = 'incorrect'
        elif fault == 'metadata': r['metadata_source_unchanged'] = False
        elif fault == 'memory': r['after_query']['memory.peak'] = '1000000001'
        elif fault == 'oom': r['after_query']['memory.events'] = 'oom 1\noom_kill 0'
        elif fault == 'affinity': r['affinity'] = [17, 18]
        elif fault == 'binary': r['library_sha256'] = 'changed'
    edit_report(study, mutate)
    assert not result(study)['verified']


def test_paged_variant_can_change_io_but_not_candidates(study):
    for name in ('new-a', 'new-b'):
        def report(r):
            r['configuration']['prefix_pages'] = '/tmp/pages.bin'
            r['prefix_pages_sha256'] = 'pagehash'
        edit_report(study, report, name)
        def rows(r):
            for row in r:
                row['stats']['stage1_reads'] = 6
                row['stats']['stage1_bytes'] = 8192
        edit_rows(study, rows, name)
    assert result(study)['verified']
    edit_rows(study, lambda rows: rows[0]['stats'].update(stage1_scored=99))
    assert not result(study)['verified']


@pytest.mark.parametrize('counter', ['stage2_reads', 'stage2_bytes', 'rerank_bytes'])
def test_paged_variant_cannot_change_suffix_or_rerank_io(study, counter):
    for name in ('new-a', 'new-b'):
        def report(r):
            r['configuration']['prefix_pages'] = '/tmp/pages.bin'
            r['prefix_pages_sha256'] = 'pagehash'
        edit_report(study, report, name)
        def rows(r):
            for row in r:
                row['stats'][counter] += 1
        edit_rows(study, rows, name)
    assert not result(study)['verified']


def test_environment_discards_inherited_category_flags(monkeypatch):
    monkeypatch.setenv('FISSIONDB_CATEGORY_SCALAR', '1')
    monkeypatch.setenv('FISSIONDB_CATEGORY_FUTURE_OPTION', '1')
    monkeypatch.setenv('FISSIONDB_CATEGORY_DIRECT', '1')
    speed.environment(SimpleNamespace(metadata_scalar=False, metadata_io='buffered'))
    assert 'FISSIONDB_CATEGORY_SCALAR' not in speed.os.environ
    assert 'FISSIONDB_CATEGORY_FUTURE_OPTION' not in speed.os.environ
    assert 'FISSIONDB_CATEGORY_DIRECT' not in speed.os.environ
    assert speed.os.environ['FISSIONDB_CATEGORY_BUFFERED'] == '1'


def test_missing_baseline_fails(study):
    source, output, _ = study
    assert not speed.summarize(output, ['new-a', 'new-b'], source)['verified']


def test_other_probe_budget_is_not_a_matching_baseline(study):
    for name in ('old-a', 'old-b'):
        edit_report(study, lambda r: r['configuration'].update(probes=1536), name)
        edit_rows(study, lambda rows: [r.update(probes=1536) for r in rows], name)
    assert not result(study)['verified']
