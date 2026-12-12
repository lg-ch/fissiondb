"""Tiny generic fixtures only: never opens a production index or corpus."""
import numpy as np
import pytest

from mutation_audit import Change, Ledger, Mutation, Predicate, State, stream_exact_cosine, verify_query


def test_delete_is_visible_to_queries_started_after_ack_but_not_retroactive():
    old = State('a', 100, 'base:0')
    ledger = Ledger(1, lambda _: old)
    ledger.append(Mutation(1, 'delete', 10, 20, (Change(0, old, None),)))
    assert verify_query(ledger, start_ns=5, end_ns=25, ids=[0], scores=[.8],
                        predicate=Predicate())['admissible_epochs'] == [0]
    with pytest.raises(AssertionError, match='No single'):
        verify_query(ledger, start_ns=21, end_ns=25, ids=[0], scores=[.8], predicate=Predicate())
    assert verify_query(ledger, start_ns=21, end_ns=25, ids=[], scores=[],
                        predicate=Predicate())['admissible_epochs'] == [1]


def test_cannot_mix_vector_and_metadata_states_within_one_query_snapshot():
    initial = {0: State('a', 100, 'old0'), 1: State('a', 100, 'old1')}
    final = {0: State('a', 100, 'new0'), 1: State('a', 100, 'new1')}
    ledger = Ledger(2, initial.__getitem__)
    ledger.append(Mutation(1, 'update', 10, 20, (Change(0, initial[0], final[0]),)))
    ledger.append(Mutation(2, 'update', 30, 40, (Change(1, initial[1], final[1]),)))
    score = lambda i, state: {'old0':.8, 'new0':.6, 'old1':.5, 'new1':.7}[state.vector_revision]
    # old0 + new1 never coexist: the writer updated 0 first.
    with pytest.raises(AssertionError, match='No single'):
        verify_query(ledger, start_ns=5, end_ns=45, ids=[0, 1], scores=[.8, .7],
                     predicate=Predicate(), expected_score=score)
    assert verify_query(ledger, start_ns=5, end_ns=45, ids=[0, 1], scores=[.6, .5],
                        predicate=Predicate(), expected_score=score)['admissible_epochs'] == [1]


def test_atomic_vector_category_and_exact_microsecond_move():
    old = State('old', 2**53, 'base:0')
    new = State('new', 2**53+1, 'update:1')
    ledger = Ledger(1, lambda _: old)
    ledger.append(Mutation(1, 'update', 10, 20, (Change(0, old, new),)))
    assert Predicate(('new',), 2**53+1, 2**53+2).matches(new)
    assert not Predicate(('new',), 2**53, 2**53+1).matches(new)
    with pytest.raises(AssertionError):
        verify_query(ledger, start_ns=21, end_ns=25, ids=[0], scores=[1],
                     predicate=Predicate(('old',)))
    with pytest.raises(ValueError):
        State('x', float(2**53), 'bad')


def test_base_live_id_spaces_repeat_delete_and_no_resurrection():
    base = State('base', 0, 'base')
    added = State('live', None, 'insert:1')
    ledger = Ledger(10, lambda _: base)
    ledger.append(Mutation(1, 'insert', 10, 20, (Change(10, None, added),)))
    assert ledger.allocated == 11 and ledger.at(10, 0) is None
    ledger.append(Mutation(2, 'delete', 30, 40, (Change(10, added, None),)))
    ledger.append(Mutation(3, 'delete', 50, 60, (Change(10, None, None),)))
    with pytest.raises(ValueError, match='resurrect'):
        ledger.append(Mutation(4, 'update', 70, 80, (Change(10, None, added),)))
    assert ledger.allocated == 11 and len(ledger.events) == 3
    with pytest.raises(ValueError, match='next allocated'):
        ledger.append(Mutation(4, 'insert', 70, 80, (Change(12, None, added),)))
    with pytest.raises(ValueError, match='unknown'):
        ledger.append(Mutation(4, 'delete', 70, 80, (Change(50, None, None),)))


def test_empty_filter_missing_date_duplicates_and_order():
    state = State('a', None, 'base')
    assert Predicate().matches(state)
    assert not Predicate(require_date=True).matches(state)
    assert not Predicate(upper_us=1).matches(state)
    assert not Predicate(categories=()).matches(state)
    ledger = Ledger(3, lambda _: state)
    for ids, scores in (([0, 0], [.8, .7]), ([0, 1], [.7, .8]), ([0], [float('nan')])):
        with pytest.raises(AssertionError):
            verify_query(ledger, start_ns=1, end_ns=2, ids=ids, scores=scores, predicate=Predicate())


def test_streaming_oracle_suppresses_old_vectors_deleted_ids_and_moves_filters():
    base = np.array([[1., 0.], [1., 0.], [0., 1.], [-1., 0.]], dtype=np.float16)
    untouched = base.copy()
    q = np.array([4., 0.])
    original_q = q.copy()
    overrides = {0: np.array([-1., 0.]), 1: None, 2: np.array([1., 0.]),
                 4: np.array([1., 1.])}
    result = stream_exact_cosine([(np.arange(2), base[:2]), (np.arange(2, 4), base[2:])],
        q, lambda ids: np.ones(len(ids), bool), replacements=overrides,
        replacement_allowed=lambda i: i != 0, top_k=10)
    assert result['ids'] == [2, 4, 3]
    assert result['rows_scanned'] == 4 and result['eligible_count'] == 3
    np.testing.assert_allclose(result['scores'], [1, 2**-.5, -1])
    np.testing.assert_array_equal(base, untouched)
    np.testing.assert_array_equal(q, original_q)


def test_streaming_oracle_exact_ties_by_id_and_detects_missing_block():
    block = np.ones((3, 2), dtype=np.float32)
    result = stream_exact_cosine([(np.arange(3), block)], [1., 1.],
                                lambda ids: ids >= 0, top_k=2)
    assert result['ids'] == [0, 1]
    with pytest.raises(ValueError, match='contiguous'):
        stream_exact_cosine([(np.array([0]), block[:1]), (np.array([2]), block[:1])],
                            [1., 1.], lambda ids: ids >= 0)
    with pytest.raises(ValueError, match='Latest metadata'):
        stream_exact_cosine([], [1., 1.], lambda ids: ids >= 0, replacements={2: [1., 1.]})
