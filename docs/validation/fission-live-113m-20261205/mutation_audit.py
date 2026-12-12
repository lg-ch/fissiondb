"""Independent, bounded helpers for a future 113M mutation qualification.

No Fission imports, index opening, corpus access, or benchmark execution. The
driver must supply an immutable base metadata lookup and a complete sequential
writer ledger. A query overlapping a mutation can observe either whole state;
all returned rows must be consistent with ONE admissible state, not one state
chosen independently per hit. ANN omission/recall is a separate oracle check.
"""
from bisect import bisect_right
from dataclasses import dataclass
import math
from typing import Callable, Iterable, Mapping

import numpy as np


@dataclass(frozen=True)
class State:
    category: str | None
    date_us: int | None
    vector_revision: str

    def __post_init__(self):
        if self.category is not None and not isinstance(self.category, str):
            raise ValueError('Category must be a string or missing')
        _timestamp(self.date_us)
        if not isinstance(self.vector_revision, str) or not self.vector_revision:
            raise ValueError('Vector revision must be explicit')


def _timestamp(value):
    if value is not None and (type(value) is not int or not -(2**63) <= value < 2**63):
        raise ValueError('Timestamp must be exact signed int64 microseconds')


@dataclass(frozen=True)
class Predicate:
    categories: tuple[str, ...] | None = None
    lower_us: int | None = None
    upper_us: int | None = None
    lower_inclusive: bool = True
    upper_inclusive: bool = False
    require_date: bool = False

    def __post_init__(self):
        _timestamp(self.lower_us)
        _timestamp(self.upper_us)

    def matches(self, state: State | None) -> bool:
        if state is None:
            return False
        if self.categories is not None and state.category not in self.categories:
            return False
        value = state.date_us
        if value is None:
            return not (self.require_date or self.lower_us is not None or self.upper_us is not None)
        if self.lower_us is not None and (value < self.lower_us or
                (value == self.lower_us and not self.lower_inclusive)):
            return False
        if self.upper_us is not None and (value > self.upper_us or
                (value == self.upper_us and not self.upper_inclusive)):
            return False
        return True


@dataclass(frozen=True)
class Change:
    doc_id: int
    before: State | None
    after: State | None


@dataclass(frozen=True)
class Mutation:
    sequence: int
    operation: str
    start_ns: int
    ack_ns: int
    changes: tuple[Change, ...]


class Ledger:
    """One writer; native group-commit calls are at most 256 records.

    Duplicate insert receipts do not create mutations. Record them separately
    and check same token + payload -> same ID, even after update/delete/reopen.
    Unknown/unacknowledged writes must be reconciled before using this ledger.
    """
    def __init__(self, base_count: int, base_state: Callable[[int], State]):
        if base_count < 0:
            raise ValueError('Negative base count')
        self.base_count = self.allocated = base_count
        self.base_state = base_state
        self.events: list[Mutation] = []
        self.starts: list[int] = []
        self.acks: list[int] = []
        self.versions: dict[int, tuple[list[int], list[State | None]]] = {}

    def at(self, doc_id: int, epoch: int) -> State | None:
        if not 0 <= epoch <= len(self.events):
            raise ValueError('Unknown epoch')
        versions = self.versions.get(doc_id)
        if versions:
            position = bisect_right(versions[0], epoch) - 1
            if position >= 0:
                return versions[1][position]
        return self.base_state(doc_id) if 0 <= doc_id < self.base_count else None

    def append(self, event: Mutation) -> None:
        if event.sequence != len(self.events) + 1:
            raise ValueError('Mutation sequence must be contiguous')
        if event.start_ns > event.ack_ns or (self.acks and event.start_ns < self.acks[-1]):
            raise ValueError('Expected nonoverlapping calls from one writer')
        if not event.changes or len({c.doc_id for c in event.changes}) != len(event.changes):
            raise ValueError('Expected nonempty, unique changed IDs')
        if event.operation not in ('insert', 'update', 'delete', 'metadata'):
            raise ValueError('Unknown mutation operation')
        # Validate everything before changing ledger state.
        if event.operation == 'insert':
            if len(event.changes) > 256 or [c.doc_id for c in event.changes] != list(
                    range(self.allocated, self.allocated + len(event.changes))):
                raise ValueError('Insert IDs must be the next allocated prefix, at most 256')
        elif len(event.changes) != 1:
            raise ValueError('Update/delete/metadata APIs commit one ID at a time')
        for change in event.changes:
            current = self.at(change.doc_id, len(self.events))
            if current != change.before:
                raise ValueError('Incorrect before state')
            if event.operation != 'insert' and not 0 <= change.doc_id < self.allocated:
                raise ValueError('Mutation of unknown ID')
            if event.operation == 'delete':
                if change.after is not None:
                    raise ValueError('Delete must leave a tombstone')
            elif change.after is None or (event.operation != 'insert' and current is None):
                raise ValueError('Update cannot resurrect a deleted ID')
            if event.operation == 'metadata' and change.after.vector_revision != current.vector_revision:
                raise ValueError('Metadata mutation cannot change the vector')
        for change in event.changes:
            epochs, states = self.versions.setdefault(change.doc_id, ([], []))
            epochs.append(event.sequence)
            states.append(change.after)
        self.events.append(event)
        self.starts.append(event.start_ns)
        self.acks.append(event.ack_ns)
        if event.operation == 'insert':
            self.allocated += len(event.changes)

    def candidate_epochs(self, start_ns: int, end_ns: int) -> range:
        if start_ns > end_ns:
            raise ValueError('Query ended before starting')
        # Conservative at equal timestamps. A call acknowledged before query
        # invocation MUST be visible. A future call cannot be visible yet.
        lower = bisect_right(self.acks, start_ns)
        upper = bisect_right(self.starts, end_ns)
        return range(lower, upper + 1)


def verify_query(ledger: Ledger, *, start_ns: int, end_ns: int,
                 ids: Iterable[int], scores: Iterable[float], predicate: Predicate,
                 top_k: int = 10,
                 expected_score: Callable[[int, State], float] | None = None,
                 score_atol: float = 3e-6) -> dict:
    """Validate membership and, optionally, vector-version scores.

    This does NOT establish recall or require that a particular eligible ID was
    found. Use stable-state exhaustive truth for those claims. Empty output is
    valid membership, but is not evidence that the filter actually is empty.
    """
    ids, scores = list(map(int, ids)), list(map(float, scores))
    if len(ids) != len(scores) or len(ids) > top_k or len(set(ids)) != len(ids):
        raise AssertionError('Invalid result lengths or duplicate IDs')
    if not all(math.isfinite(s) for s in scores):
        raise AssertionError('Nonfinite result score')
    if any(scores[i] < scores[i+1] - score_atol for i in range(len(scores)-1)):
        raise AssertionError('Scores are not descending')
    possible = []
    for epoch in ledger.candidate_epochs(start_ns, end_ns):
        consistent = True
        for doc_id, score in zip(ids, scores):
            state = ledger.at(doc_id, epoch)
            if not predicate.matches(state):
                consistent = False
                break
            if expected_score is not None and not math.isclose(
                    score, expected_score(doc_id, state), abs_tol=score_atol, rel_tol=0):
                consistent = False
                break
        if consistent:
            possible.append(epoch)
    if not possible:
        raise AssertionError('No single admissible snapshot explains the whole result')
    return {'admissible_epochs': possible, 'membership_checked': True,
            'vector_scores_checked': expected_score is not None, 'recall_checked': False}


def stream_exact_cosine(blocks: Iterable[tuple[np.ndarray, np.ndarray]], query,
                        allowed: Callable[[np.ndarray], np.ndarray], *,
                        replacements: Mapping[int, np.ndarray | None] | None = None,
                        replacement_allowed: Callable[[int], bool] | None = None,
                        top_k: int = 10) -> dict:
    """Exhaustive independent cosine oracle with bounded block working space.

    Blocks supply increasing contiguous IDs and original decoded stored vectors.
    Every ID in replacements suppresses its old base/live row. Non-None values
    supply the latest vector; None denotes a tombstone. Newly inserted IDs may
    also be supplied as replacements. Metadata predicates are evaluated by
    independent callbacks, NEVER by the native filter under test.

    Uses float64 cosine, scores descending and ID ascending for exact ties.
    Native float32 score differences require an explicit tolerance/tie audit.
    Caller must verify full source coverage/hash and separately cap its cgroup.
    """
    if top_k < 1:
        raise ValueError('top_k must be positive')
    q = np.array(query, dtype=np.float64, copy=True)
    if q.ndim != 1 or not np.isfinite(q).all() or np.linalg.norm(q) == 0:
        raise ValueError('Invalid query vector')
    q /= np.linalg.norm(q)
    replacements = {} if replacements is None else replacements
    changed = np.asarray(sorted(replacements), dtype=np.int64)
    best_ids, best_scores = np.empty(0, dtype=np.int64), np.empty(0, dtype=np.float64)
    seen = eligible = 0
    last_id = None

    def offer(ids, values):
        nonlocal best_ids, best_scores, eligible
        if not len(ids):
            return
        values = np.asarray(values, dtype=np.float64)
        norms = np.linalg.norm(values, axis=1)
        if not np.isfinite(values).all() or np.any(norms == 0):
            raise ValueError('Invalid corpus vector')
        scores = (values @ q) / norms
        eligible += len(ids)
        all_ids = np.concatenate((best_ids, ids))
        all_scores = np.concatenate((best_scores, scores))
        chosen = np.lexsort((all_ids, -all_scores))[:top_k]
        best_ids, best_scores = all_ids[chosen], all_scores[chosen]

    for ids, vectors in blocks:
        ids = np.asarray(ids, dtype=np.int64)
        vectors = np.asarray(vectors)
        if ids.ndim != 1 or vectors.shape != (len(ids), len(q)):
            raise ValueError('Invalid block dimensions')
        if not len(ids):
            continue
        if np.any(np.diff(ids) != 1) or (last_id is not None and ids[0] != last_id + 1):
            raise ValueError('Blocks must be ordered and contiguous')
        last_id = int(ids[-1])
        seen += len(ids)
        mask = np.asarray(allowed(ids), dtype=bool)
        if mask.shape != ids.shape:
            raise ValueError('Predicate must return one boolean per ID')
        mask = mask & ~np.isin(ids, changed)
        offer(ids[mask], vectors[mask])
    if replacements and replacement_allowed is None:
        raise ValueError('Latest metadata callback required for replacements')
    for doc_id, vector in sorted(replacements.items()):
        if vector is not None and replacement_allowed(doc_id):
            values = np.asarray(vector)
            if values.shape != q.shape:
                raise ValueError('Invalid replacement dimensions')
            offer(np.asarray([doc_id], dtype=np.int64), values[None, :])
    return {'ids': best_ids.tolist(), 'scores': best_scores.tolist(),
            'rows_scanned': seen, 'eligible_count': eligible,
            'oracle': 'exhaustive float64 cosine on supplied current stored vectors'}
