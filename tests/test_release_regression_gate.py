"""Small synthetic ABBA artifacts exercise the release gate without native IO."""
import importlib.util
import json
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    'release_regression_gate', Path(__file__).with_name('check_release_regression.py'))
GATE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(GATE)


def make_pass(directory, *, score_ms=20.0, elapsed=40.0, cpu=24_000_000):
    directory.mkdir()
    rows = []
    for query in range(600, 1200):
        stats = dict.fromkeys(GATE.TIMINGS, 1.0)
        stats.update(score_ms=score_ms, total_ms=elapsed, owned_bytes=100_000)
        stats.update(dict.fromkeys(GATE.WORK_COUNTERS, 100))
        rows.append(dict(query=query, ms=elapsed, recall=1.0,
                         ids=list(range(10)), scores=[0.9]*10, stats=stats))
    report = dict(matching_ids_scores_and_work_counts=True,
        query_order=list(range(600, 1200)), input_identities={}, historical_inputs={},
        cpu_affinity=[5], memory_events=dict(max=0, oom=0, oom_kill=0, oom_group_kill=0),
        rss_peak_bytes=100_000, cgroup_peak_bytes=200_000,
        cgroup_initial=dict(cpu_stat=dict(usage_usec=100)),
        cgroup_final=dict(cpu_stat=dict(usage_usec=100+cpu)))
    write_pass(directory, report, rows)
    return report, rows


def write_pass(directory, report, rows):
    (directory/'report.json').write_text(json.dumps(report))
    (directory/'queries.jsonl').write_text(''.join(json.dumps(row)+'\n' for row in rows))


def make_abba(tmp_path, **new):
    for label in ('old-a','new-a','new-b','old-b'):
        make_pass(tmp_path/label, **(new if label.startswith('new') else {}))


def test_identical_valid_passes_succeed(tmp_path):
    make_abba(tmp_path)
    result = GATE.compare(tmp_path)
    assert result['passed'] and result['failures'] == []
    assert set(result['ratios'].values()) == {1.0}


@pytest.mark.parametrize('where', ['elapsed','score','read','result','recall'])
@pytest.mark.parametrize('bad', [float('nan'), float('inf'), -float('inf')])
def test_nonfinite_row_metric_is_rejected(tmp_path, where, bad):
    report, rows = make_pass(tmp_path/'pass')
    if where == 'elapsed': rows[0]['ms'] = bad
    elif where in ('score','read'): rows[0]['stats'][where+'_ms'] = bad
    elif where == 'result': rows[0]['scores'][0] = bad
    else: rows[0]['recall'] = bad
    write_pass(tmp_path/'pass', report, rows)
    with pytest.raises(ValueError): GATE.read_pass(tmp_path/'pass')


@pytest.mark.parametrize('where', ['score','elapsed','work','owned','memory','cpu_initial','cpu_backwards','cpu_zero'])
def test_negative_or_nonincreasing_metrics_are_rejected(tmp_path, where):
    report, rows = make_pass(tmp_path/'pass')
    if where == 'score': rows[0]['stats']['score_ms'] = -1
    elif where == 'elapsed': rows[0]['ms'] = -1
    elif where == 'work': rows[0]['stats']['stage1_reads'] = -1
    elif where == 'owned': rows[0]['stats']['owned_bytes'] = -1
    elif where == 'memory': report['cgroup_peak_bytes'] = -1
    elif where == 'cpu_initial': report['cgroup_initial']['cpu_stat']['usage_usec'] = -1
    elif where == 'cpu_backwards': report['cgroup_final']['cpu_stat']['usage_usec'] = 99
    else: report['cgroup_final']['cpu_stat']['usage_usec'] = 100
    write_pass(tmp_path/'pass', report, rows)
    with pytest.raises(ValueError): GATE.read_pass(tmp_path/'pass')


@pytest.mark.parametrize('bad', [float('nan'), float('inf'), -1, True])
def test_cpu_counter_is_a_nonnegative_integer(tmp_path, bad):
    report, rows = make_pass(tmp_path/'pass')
    report['cgroup_final']['cpu_stat']['usage_usec'] = bad
    write_pass(tmp_path/'pass', report, rows)
    with pytest.raises(ValueError): GATE.read_pass(tmp_path/'pass')


@pytest.mark.parametrize('change, expected', [
    (dict(score_ms=22.01), 'score_mean_ms'),
    (dict(cpu=26_401_000), 'cpu_ms_per_query'),
    (dict(elapsed=48.01), 'median_ms'),
])
def test_compute_and_latency_regressions_still_fail(tmp_path, change, expected):
    make_abba(tmp_path, **change)
    result = GATE.compare(tmp_path)
    assert not result['passed'] and expected in result['failures']
    assert result['thresholds'] == dict(compute_ratio=1.10, latency_ratio=1.20)


def test_finite_but_zero_scoring_is_not_an_improvement(tmp_path):
    make_abba(tmp_path, score_ms=0)
    with pytest.raises(ValueError): GATE.compare(tmp_path)


def test_finite_values_cannot_produce_a_nonfinite_ratio(tmp_path):
    for label in ('old-a','new-a','new-b','old-b'):
        make_pass(tmp_path/label, score_ms=1e308 if label.startswith('new') else 1e-308)
    with pytest.raises(ValueError): GATE.compare(tmp_path)


@pytest.mark.parametrize('bad', [float('nan'), float('inf'), -1, 0, True])
def test_invalid_threshold_rejected_before_reading_artifacts(tmp_path, bad):
    with pytest.raises(ValueError): GATE.compare(tmp_path, compute_ratio=bad)


def test_saved_success_flag_does_not_hide_changed_work_counts(tmp_path):
    make_abba(tmp_path)
    directory=tmp_path/'new-a'
    report, rows = GATE.read_pass(directory)
    rows[0]['stats']['stage1_reads'] += 1
    write_pass(directory, report, rows)
    with pytest.raises(ValueError, match='work counts'): GATE.compare(tmp_path)


def test_oom_group_event_rejected(tmp_path):
    make_abba(tmp_path)
    directory=tmp_path/'new-a'
    report, rows = GATE.read_pass(directory)
    report['memory_events']['oom_group_kill']=1
    write_pass(directory, report, rows)
    with pytest.raises(ValueError, match='Memory limit'): GATE.compare(tmp_path)
