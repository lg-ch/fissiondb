"""Query selection only: no GPU, corpus reads, or ground-truth generation."""
import copy
import importlib.util
from pathlib import Path
import random

import pytest

SPEC = importlib.util.spec_from_file_location('lexical_truth_panel_test', Path(__file__).with_name('truth.py'))
TRUTH = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(TRUTH)


def fixture():
    splits = {f'c{i:03}': 'calibration' for i in range(32)}
    splits.update({f'v{i:03}': 'validation' for i in range(256)})
    prior = dict(queries=[dict(id=f'c{i:03}', split='calibration') for i in reversed(range(16))]
                 + [dict(id=f'v{i:03}', split='validation') for i in range(64)])
    return splits, prior


def test_original_selection_is_backward_compatible():
    splits, _ = fixture()
    historical = {'c031', 'v255'}
    rng = random.Random(20261122)
    expected = {part: rng.sample(sorted(q for q, p in splits.items() if p == part and q not in historical), n)
                for part, n in [('calibration', 16), ('validation', 64)]}
    assert TRUTH.select_query_ids(splits, historical, 20261122) == expected


def test_new_validation_reuses_calibration_and_excludes_prior_and_pilot():
    splits, prior = fixture()
    original = copy.deepcopy(prior)
    historical = {'v100', 'v200', 'c031'}
    selected = TRUTH.select_query_ids(splits, historical, 20261123, prior)
    assert selected['calibration'] == [r['id'] for r in prior['queries'][:16]]
    assert len(selected['validation']) == len(set(selected['validation'])) == 64
    assert not set(selected['validation']).intersection(historical | {r['id'] for r in prior['queries']})
    assert all(splits[q] == 'validation' for q in selected['validation'])
    assert selected == TRUTH.select_query_ids(splits, historical, 20261123, prior)
    assert selected['validation'] != TRUTH.select_query_ids(splits, historical, 20261124, prior)['validation']
    assert prior == original


@pytest.mark.parametrize('mutation', ['duplicate', 'missing', 'wrong_split', 'wrong_count', 'invalid_id'])
def test_prior_panel_must_be_complete_unique_and_match_source_split(mutation):
    splits, prior = fixture()
    if mutation == 'duplicate':
        prior['queries'][-1] = prior['queries'][-2].copy()
    elif mutation == 'missing':
        prior['queries'].pop()
    elif mutation == 'wrong_split':
        splits[prior['queries'][0]['id']] = 'validation'
    elif mutation == 'wrong_count':
        prior['queries'][0]['split'] = 'validation'
    else:
        prior['queries'][0]['id'] = 42
    with pytest.raises(ValueError, match='Prior panel'):
        TRUTH.select_query_ids(splits, set(), 20261123, prior)


def test_historical_calibration_overlap_and_insufficient_pool_are_rejected():
    splits, prior = fixture()
    with pytest.raises(ValueError, match='historical pilot'):
        TRUTH.select_query_ids(splits, {'c000'}, 20261123, prior)
    historical = {q for q, part in splits.items() if part == 'validation'}
    with pytest.raises(ValueError):
        TRUTH.select_query_ids(splits, historical, 20261123, prior)
