"""Pure controller guards; no process, corpus, SQLite or GPU work."""
import copy
import importlib.util
from pathlib import Path
import statistics

import pytest

SPEC = importlib.util.spec_from_file_location('filtered_controller_test', Path(__file__).with_name('measure_filtered.py'))
M = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(M)


def memory():
    return {'memory.max': '1000000000', 'memory.peak': '800000000',
            'memory.swap.max': '0', 'memory.events': 'oom 0\noom_kill 0\nmax 5'}


def test_libraries_must_match_the_ones_that_built_the_metadata(tmp_path):
    native,cascade=tmp_path/'native.so',tmp_path/'cascade.so'
    native.write_bytes(b'fixture native');cascade.write_bytes(b'fixture cascade')
    preparation={'libraries':{'bmw-native.so':M.digest(native),'cascade256.so':M.digest(cascade)}}
    M.checked_libraries(preparation,native,cascade)
    native.write_bytes(b'different native')
    with pytest.raises(ValueError,match='bmw-native.so'):
        M.checked_libraries(preparation,native,cascade)
    preparation['libraries']['bmw-native.so']=M.digest(native)
    cascade.write_bytes(b'different cascade')
    with pytest.raises(ValueError,match='cascade256.so'):
        M.checked_libraries(preparation,native,cascade)


def observation(timeout_count=0, error_count=0):
    ids = [str(i) for i in range(16)]
    rows = [dict(query_id=i, ordinal=int(i), status='ok', split='calibration', regime='retained',
        case='cat1', probes=24576, resources=memory(), lexical_exact=True, fusion_exact=True,
        filter_exact=True, rrf_recall_at_10=.99) for i in ids]
    for i in range(timeout_count):
        rows[i]['status'] = 'timeout'
    for i in range(timeout_count, timeout_count+error_count):
        rows[i]['status'] = 'error'
    good = len(rows)-timeout_count-error_count
    result = dict(completed=good, timeouts=timeout_count, errors=error_count,
        all_queries_rrf_recall_at_10={'mean': statistics.mean(r['rrf_recall_at_10'] if r['status']=='ok' else 0.0 for r in rows)},
        rrf_recall_at_10={'mean': .99 if good else None}, lexical_all_exact=bool(good),
        fusion_all_exact=bool(good), filter_all_exact=bool(good))
    report = dict(case='cat1', split='calibration', probes=24576, queries=16, result=result,
        source_unchanged=True, affinity=[17], opening={'initial_eviction_seconds': .1},
        direct_descriptors={name:[dict(direct=True, read_only=True)] for name in ('base','prefix','suffix')},
        metadata_columns={name:dict(direct=False) for name in ('group2','group100','date')},
        metadata_io='buffered-asynchronous', vector_io='direct',
        **{key:memory() for key in ('before_open','after_open','after_queries','after_close')})
    return report, rows, dict(case='cat1', split='calibration', probes=24576, regime='retained', expected_ids=ids)


def test_uncensored_pass_and_timeout_accounting_use_all_queries():
    report, rows, options = observation()
    assert M.checked_pass(report, rows, **options)['quality'] == .99
    report, rows, options = observation(timeout_count=4)
    checked = M.checked_pass(report, rows, **options)
    assert checked['quality'] == statistics.mean([0.0]*4+[.99]*12)
    assert not M.decision('cat1', checked, 24576)['validate']
    report['result']['all_queries_rrf_recall_at_10']['mean'] = .99
    with pytest.raises(ValueError, match='raw observations'):
        M.checked_pass(report, rows, **options)


@pytest.mark.parametrize('change', ['drop','duplicate','foreign','ordinal','split','regime','case','probes'])
def test_pass_cannot_drop_or_replace_a_slow_query(change):
    report, rows, options = observation()
    if change == 'drop': rows.pop()
    elif change == 'duplicate': rows[-1]['query_id'] = rows[0]['query_id']
    elif change == 'foreign': rows[-1]['query_id'] = 'validation-leak'
    else: rows[-1][change] = 'wrong'
    with pytest.raises(ValueError): M.checked_pass(report, rows, **options)


@pytest.mark.parametrize('field,value', [('memory.max','2000000000'), ('memory.peak','1000000001'),
    ('memory.swap.max','1'), ('memory.events','oom 1\noom_kill 0')])
def test_memory_envelope_and_oom_are_checked_per_query(field,value):
    report, rows, options = observation()
    rows[-1]['resources'][field] = value
    with pytest.raises(ValueError, match='memory/swap/OOM'):
        M.checked_pass(report, rows, **options)


@pytest.mark.parametrize('key', ['lexical_exact','fusion_exact','filter_exact'])
def test_success_status_cannot_hide_a_correctness_failure(key):
    report, rows, options = observation()
    rows[-1][key] = False
    with pytest.raises(ValueError, match='exactness/filter'):
        M.checked_pass(report, rows, **options)


def test_source_affinity_and_actual_direct_io_are_required():
    report, rows, options = observation()
    for field,value in [('source_unchanged',False), ('affinity',[18])]:
        bad=copy.deepcopy(report);bad[field]=value
        with pytest.raises(ValueError): M.checked_pass(bad,rows,**options)
    report['direct_descriptors']['prefix'][0]['direct']=False
    with pytest.raises(ValueError,match='O_DIRECT'):M.checked_pass(report,rows,**options)


@pytest.mark.parametrize('change', ['direct', 'missing_column', 'missing_flag', 'different_mode'])
def test_metadata_preserves_the_validated_buffered_asynchronous_path(change):
    report, rows, options = observation()
    if change == 'direct': report['metadata_columns']['date']['direct'] = True
    elif change == 'missing_column': report['metadata_columns'].pop('date')
    elif change == 'missing_flag': report['metadata_columns']['date'].pop('direct')
    else: report['metadata_io'] = 'direct'
    with pytest.raises(ValueError, match='buffered asynchronous'):
        M.checked_pass(report, rows, **options)


@pytest.mark.parametrize('change', ['empty_group', 'writable', 'different_mode'])
def test_vector_io_cannot_be_inferred_from_an_empty_or_wrong_descriptor_group(change):
    report, rows, options = observation()
    if change == 'empty_group': report['direct_descriptors']['prefix'] = []
    elif change == 'writable': report['direct_descriptors']['prefix'][0]['read_only'] = False
    else: report['vector_io'] = 'buffered'
    with pytest.raises(ValueError, match='O_DIRECT'):
        M.checked_pass(report, rows, **options)


def attempt(probes, quality, timeouts=0, errors=0, case='cat1'):
    checked=dict(completed=16-timeouts-errors,timeouts=timeouts,errors=errors,quality=quality)
    return dict(probes=probes,report=f'/evidence/{probes}.json',report_sha256=str(probes),
                **checked,**M.decision(case,checked,probes))


def test_probe_selection_stops_at_first_success_and_keeps_unmet_target_explicit():
    first=attempt(24576,.97); second=attempt(49152,.99)
    assert not first['stop'] and second['stop']
    selected=M.select_case([first,second])
    assert selected['probes']==49152 and selected['target_met'] and selected['validate']
    assert not M.select_case([first,attempt(200000,.94)])['target_met']
    assert M.decision('unfiltered',dict(completed=16,timeouts=0,errors=0,quality=.9),24576)['stop']


@pytest.mark.parametrize('timeouts,errors,validate', [(1,0,True),(3,0,True),(4,0,False),(16,0,False),(0,1,False)])
def test_lexical_censoring_never_justifies_more_vector_probes(timeouts,errors,validate):
    first=attempt(24576,.97); last=attempt(49152,.8,timeouts,errors)
    assert last['stop']
    selected=M.select_case([first,last])
    assert selected['probes']==24576 and selected['validate'] is validate and not selected['target_met']
    assert selected['censoring_report']==last['report']


def test_schedule_has_two_full_passes_per_regime_and_keeps_censored_cases_explicit():
    choices={case:M.select_case([attempt(24576,.99,case=case)]) for case in M.CASES}
    schedule=M.validation_schedule(choices)
    assert len(schedule)==24 and len({r['name'] for r in schedule})==24
    for case in M.CASES:
        assert [r['regime'] for r in schedule if r['case']==case]==['retained','evicted','evicted','retained']
    choices['date01']=M.select_case([attempt(24576,0,timeouts=16)])
    assert len(M.validation_schedule(choices))==20 and 'date01' in choices
    del choices['date01']
    with pytest.raises(ValueError):M.validation_schedule(choices)
