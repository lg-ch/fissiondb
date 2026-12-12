"""Experimental atomic live overlay for a verified immutable vector base.

The SQLite WAL is the sole publication boundary: text, global BM25 statistics,
metadata, replacement f16 vectors, base shadows and visible sequence commit
atomically. This is a bounded delta, not an indefinitely growing vector index.
Admission stops at the configured delta/shadow limits. Mapped collections can
be consolidated offline into a new directory with collection_compact.compact.
The original base and its metadata columns must remain immutable.
"""
from __future__ import annotations

from array import array
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import heapq
import json
import math
import threading
import time

from .text import TextIndex, _integer, _MAX_RESULTS, reciprocal_rank_fusion


class LiveBackpressure(RuntimeError):
    """No mutation was accepted: drain pending work or compact the overlay."""


class LiveConflict(ValueError):
    """An operation ID or expected document revision conflicts with history."""


@dataclass(frozen=True)
class LiveReceipt:
    sequence: int
    doc_id: int
    revision: int
    operation_id: str
    accepted_at: float
    visible: bool


_STATE = ('ready', 'accepted_seq', 'visible_seq', 'generation', 'pending',
          'pending_bytes', 'accepted_delta', 'accepted_shadows', 'delta_vectors',
          'shadow_assignments', 'last_publish_at', 'error')


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False,
                      allow_nan=False)


class LiveHybridIndex:
    """Durable stable-ID mutations, made visible by bounded atomic publication.

    Call prepare_base() explicitly once before submitting or searching. The
    caller must first establish identical IDs, text and metadata in the verified
    immutable base and TextIndex; mapping verification here checks IDs, not the
    semantic provenance of the original text/vector relationship.

    submit_* returns after the journal COMMIT (accepted, not necessarily visible).
    A repeated operation_id with the identical canonical request returns its
    original sequence without reapplying it. expected_revision compares against
    the latest ACCEPTED revision, including queued mutations. Upsert explicitly
    permits resurrection; metadata replaces the complete previous metadata.

    refresh_interval is 60..300 seconds. Full batches trigger immediately; the
    age deadline triggers a partial batch. It is a scheduling target, not a
    latency SLA under an overloaded or failing disk. max_pending bounds queued
    operations. Delta vectors and shadows have hard admission caps. The complete
    shadow array consumes at most 32 MiB per search; delta scoring streams 256
    rows at a time and uses the base's exact f16 rerank kernel. This adapter is
    for immutable 1..1024-dimensional cascade adapters.

    query_sessions opts into 1..text.readers concurrent searches (default 1).
    Extra adapter fork() sessions share immutable data and own their scratch.
    Each search pins its own SQLite snapshot; FIFO admission happens before any
    reader lease. Active sessions are bounded, but waiting caller threads are
    not. More sessions multiply native scratch, lexical eligibility and shadow
    buffers (up to 32 MiB of shadows per session), not the immutable base. Query
    budgets on the supplied adapter must be changed only between search passes.

    The coordinator owns the write lease and its extra forked sessions, not the
    lifetime of the supplied text and vector handles. close() stops the worker, waits for active calls and
    leaves any accepted pending journal durable for the next coordinator.
    """
    def __init__(self, text: TextIndex, vector_query, *, refresh_interval=60,
                 max_pending=4096, max_batch=256, max_delta_vectors=100000,
                 max_shadow_assignments=4194304, start_worker=True,
                 query_sessions=1):
        import fcntl
        if not isinstance(text, TextIndex):
            raise TypeError('text must be a TextIndex')
        self.text, self.vector_query = text, vector_query
        # Older third-party adapters implement the original 1024d protocol.
        self.dimension = _integer(getattr(vector_query, 'dim', 1024), 1, 1024, 'vector dimension')
        self.vector_bytes = self.dimension * 2
        self.query_sessions = _integer(query_sessions, 1, text.readers, 'query_sessions')
        self.refresh_interval = float(refresh_interval)
        if not math.isfinite(self.refresh_interval) or not 60 <= self.refresh_interval <= 300:
            raise ValueError('refresh_interval must be between 60 and 300 seconds')
        self.max_pending = _integer(max_pending, 1, 1000000, 'max_pending')
        self.max_batch = _integer(max_batch, 1, 256, 'max_batch')
        self.max_delta_vectors = _integer(max_delta_vectors, 1, 100000, 'max_delta_vectors')
        self.max_shadow_assignments = _integer(max_shadow_assignments, 1, 4194304,
                                              'max_shadow_assignments')
        self._condition = threading.Condition()
        self._active = 0
        self._closed = False
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._worker = None
        self._worker_native_id = None
        self._failure = None
        self._available_queries = deque()
        self._query_waiters = deque()
        self._active_queries = 0
        self._owned_queries = []
        self._token = object()
        self._file_lock = None
        self._binding = _json(vector_query.binding_fingerprint())
        self._limits = _json(dict(max_pending=self.max_pending, max_batch=self.max_batch,
            max_delta_vectors=self.max_delta_vectors,
            max_shadow_assignments=self.max_shadow_assignments,
            refresh_interval=self.refresh_interval, vector_bytes=self.vector_bytes,
            ordered_fields=dict(text.ordered_fields),
            float_specs={k: v.decimals for k, v in text.float_specs.items()}))
        if dict(text.ordered_fields) != dict(vector_query.index.ordered_fields):
            raise ValueError('Text/vector ordered metadata declarations must agree')
        if {k: v.decimals for k, v in text.float_specs.items()} != {
                k: v.decimals for k, v in vector_query.index.float_specs.items()}:
            raise ValueError('Text/vector FloatSpec must agree')
        try:
            self._file_lock = open(str(text.path) + '.live.lock', 'a+b')
            try:
                fcntl.flock(self._file_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError('Another writer or live coordinator owns this TextIndex') from None
            if text._live_token is not None:
                raise RuntimeError('TextIndex already has a live coordinator')
            text._live_token = self._token
            self._initialize_query_sessions()
            self._initialize()
            if start_worker:
                self._worker = threading.Thread(target=self._run, name='fission-live-publisher', daemon=True)
                self._worker.start()
        except BaseException:
            self._close_query_sessions()
            if text._live_token is self._token:
                text._live_token = None
            if self._file_lock is not None:
                self._file_lock.close()
            raise

    def _initialize_query_sessions(self):
        """Fork only scratch; the adapter owns shared immutable-state lifetime."""
        self._available_queries.append(self.vector_query)
        for _ in range(self.query_sessions-1):
            fork = getattr(self.vector_query, 'fork', None)
            if not callable(fork):
                raise ValueError('Multiple query sessions require an adapter with shared-state fork()')
            session = fork()
            if session is self.vector_query or any(session is q for q in self._owned_queries):
                raise ValueError('fork() must return a distinct query session')
            self._owned_queries.append(session)
            if (_json(session.binding_fingerprint()) != self._binding or
                    session.rerank != self.vector_query.rerank):
                raise ValueError('Forked query session differs from the immutable binding or budgets')
            self._available_queries.append(session)

    def _close_query_sessions(self):
        first_error = None
        for session in reversed(self._owned_queries):
            try:
                session.close()
            except BaseException as exc:
                first_error = first_error or exc
        self._owned_queries.clear()
        self._available_queries.clear()
        return first_error

    @contextmanager
    def _query_session(self):
        # FIFO admission bounds active scratch/SQLite snapshots, not the number
        # of caller threads waiting. Queueing time is part of search latency.
        started = time.perf_counter()
        ticket = object()
        session = None
        with self._condition:
            self._query_waiters.append(ticket)
            self._condition.notify_all()
            try:
                while True:
                    if self._closed:
                        raise RuntimeError('LiveHybridIndex is closed')
                    if self._query_waiters[0] is ticket and self._available_queries:
                        session = self._available_queries.popleft()
                        self._query_waiters.popleft()
                        self._active_queries += 1
                        self._condition.notify_all()
                        break
                    self._condition.wait()
            except BaseException:
                if ticket in self._query_waiters:
                    self._query_waiters.remove(ticket)
                if session is not None:
                    self._available_queries.appendleft(session)
                    self._active_queries -= 1
                self._condition.notify_all()
                raise
        try:
            # Query budgets are runtime settings, outside the immutable binding.
            # As with a single adapter, callers must configure them between
            # query passes, never mutate them concurrently with searches.
            if session is not self.vector_query:
                for name in ('probes', 'pool', 'rerank'):
                    if hasattr(self.vector_query, name):
                        setattr(session, name, getattr(self.vector_query, name))
            yield session, (time.perf_counter()-started)*1000
        finally:
            with self._condition:
                self._available_queries.append(session)
                self._active_queries -= 1
                self._condition.notify_all()

    def _initialize(self):
        with self.text._lease(True, _live_token=self._token) as c:
            c.execute('BEGIN IMMEDIATE')
            try:
                self.text._check_ordered_schema(c)
                marker = c.execute("SELECT value FROM config WHERE key='live_hybrid_owner'").fetchone()
                generation = self._generation(c)
                if marker is None:
                    if generation != self.vector_query.expected_text_generation:
                        raise ValueError('Text generation differs from the verified immutable binding')
                    count = c.execute('SELECT count(*) FROM postings_docsize').fetchone()[0]
                    if count != self.vector_query.documents:
                        raise ValueError('Text document count differs from the verified immutable binding')
                    c.execute('CREATE TABLE live_state (id INTEGER PRIMARY KEY CHECK(id=1), '
                              'binding TEXT NOT NULL, limits TEXT NOT NULL, ready INTEGER NOT NULL, '
                              'accepted_seq INTEGER NOT NULL, visible_seq INTEGER NOT NULL, '
                              'generation INTEGER NOT NULL, pending INTEGER NOT NULL, '
                              'pending_bytes INTEGER NOT NULL, accepted_delta INTEGER NOT NULL, '
                              'accepted_shadows INTEGER NOT NULL, delta_vectors INTEGER NOT NULL, '
                              'shadow_assignments INTEGER NOT NULL, last_publish_at REAL, error TEXT)')
                    c.execute('INSERT INTO live_state VALUES (1,?,?,0,0,0,?,0,0,0,0,0,0,NULL,NULL)',
                              (self._binding, self._limits, generation))
                    c.execute('CREATE TABLE live_base_assignments (doc_id INTEGER NOT NULL, '
                              'cell INTEGER NOT NULL, pos INTEGER NOT NULL, PRIMARY KEY(cell,pos)) WITHOUT ROWID')
                    c.execute('CREATE INDEX live_base_by_doc ON live_base_assignments(doc_id,cell,pos)')
                    c.execute('CREATE TABLE live_shadows (cell INTEGER NOT NULL, pos INTEGER NOT NULL, '
                              'PRIMARY KEY(cell,pos)) WITHOUT ROWID')
                    c.execute('CREATE TABLE live_vectors (doc_id INTEGER PRIMARY KEY REFERENCES documents(id) '
                              f'ON DELETE CASCADE, vector BLOB NOT NULL CHECK(length(vector)={self.vector_bytes}))')
                    c.execute('CREATE TABLE live_revisions (doc_id INTEGER PRIMARY KEY, '
                              'accepted_revision INTEGER NOT NULL, visible_revision INTEGER NOT NULL, '
                              'accepted_exists INTEGER NOT NULL, base_count INTEGER NOT NULL)')
                    c.execute('CREATE TABLE live_operations (seq INTEGER PRIMARY KEY, operation_id TEXT NOT NULL UNIQUE, '
                              'digest TEXT NOT NULL, doc_id INTEGER NOT NULL, revision INTEGER NOT NULL, '
                              'accepted_at REAL NOT NULL, kind TEXT NOT NULL, body TEXT, metadata TEXT, '
                              'vector BLOB, payload_bytes INTEGER NOT NULL)')
                    c.execute("INSERT INTO config VALUES ('live_hybrid_owner','1')")
                else:
                    if marker not in (('1',), ('2',)):
                        raise ValueError('Unsupported live coordinator format')
                    saved = c.execute('SELECT binding,limits FROM live_state WHERE id=1').fetchone()
                    if saved != (self._binding, self._limits):
                        raise ValueError('Immutable binding or persisted live limits differ')
                    state = self._state(c)
                    if generation != state['generation']:
                        raise RuntimeError('Text generation changed outside the live coordinator')
                c.execute('COMMIT')
            except BaseException:
                if c.in_transaction:
                    c.execute('ROLLBACK')
                raise

    @staticmethod
    def _generation(c):
        return int(c.execute("SELECT value FROM config WHERE key='generation'").fetchone()[0])

    @staticmethod
    def _state(c):
        row = c.execute('SELECT ' + ','.join(_STATE) + ' FROM live_state WHERE id=1').fetchone()
        if row is None:
            raise RuntimeError('Missing live coordinator state')
        return dict(zip(_STATE, row))

    def _checked(self, c, *, ready=True, writing=False):
        self.text._check_ordered_schema(c)
        state = self._state(c)
        if self._generation(c) != state['generation']:
            raise RuntimeError('Text generation changed outside the live coordinator')
        if ready and not state['ready']:
            raise RuntimeError('Call prepare_base() before using the live overlay')
        if writing and (state['error'] or self._failure):
            raise RuntimeError('Live publication failed; pending journal retained: ' +
                               str(state['error'] or self._failure))
        return state

    @contextmanager
    def _call(self):
        with self._condition:
            if self._closed:
                raise RuntimeError('LiveHybridIndex is closed')
            self._active += 1
        try:
            yield
        finally:
            with self._condition:
                self._active -= 1
                self._condition.notify_all()

    def _check_binding(self, query=None):
        if _json((self.vector_query if query is None else query).binding_fingerprint()) != self._binding:
            raise RuntimeError('Immutable vector binding changed')

    def prepare_base(self):
        """Explicit disk-backed full assignment validation; return True once.

        No vectors are copied. A failed or interrupted build rolls back fully,
        and can be retried. This initial map can be large on disk. Queries and
        submissions are refused until READY is atomically committed.
        """
        with self._call(), self.text._lease(True, _live_token=self._token) as c:
            self._check_binding()
            c.execute('BEGIN IMMEDIATE')
            try:
                state = self._checked(c, ready=False, writing=True)
                if state['ready']:
                    c.execute('COMMIT')
                    return False
                c.execute('DELETE FROM live_base_assignments')
                rows = []
                for doc, cell, pos in self.vector_query.iter_assignments():
                    rows.append((_integer(doc, 0, 2**32-2, 'document ID'),
                                 _integer(cell, 0, self.vector_query.cells-1, 'cell'),
                                 _integer(pos, 0, 2**32-1, 'position')))
                    if len(rows) == 256:
                        c.executemany('INSERT INTO live_base_assignments VALUES (?,?,?)', rows)
                        rows.clear()
                c.executemany('INSERT INTO live_base_assignments VALUES (?,?,?)', rows)
                # Cover both directions, allowing the base's multiple assignments.
                missing = c.execute('SELECT 1 FROM live_base_assignments AS a LEFT JOIN '
                    'documents AS d ON d.id=a.doc_id WHERE d.id IS NULL LIMIT 1').fetchone()
                uncovered = c.execute('SELECT 1 FROM postings_docsize AS d WHERE NOT EXISTS '
                    '(SELECT 1 FROM live_base_assignments AS a WHERE a.doc_id=d.id) LIMIT 1').fetchone()
                if missing or uncovered:
                    raise ValueError('Immutable assignment IDs differ from TextIndex documents')
                self._check_binding()
                c.execute('UPDATE live_state SET ready=1 WHERE id=1')
                c.execute('COMMIT')
                return True
            except BaseException:
                if c.in_transaction:
                    c.execute('ROLLBACK')
                raise

    def submit_upsert(self, doc_id, text, vector, metadata=None, *, operation_id,
                      expected_revision=None):
        validated = self.text._document((doc_id, text, metadata))
        packed = self.vector_query.normalize_vector_f16(vector)
        if not isinstance(packed, bytes) or len(packed) != self.vector_bytes:
            raise ValueError(f'Vector adapter must return exactly {self.vector_bytes} f16 bytes')
        doc, body, keys, ordered, estimate = validated
        encoded = _json([keys, [(field, key.hex()) for field, key in sorted(ordered)]])
        return self._submit(doc, 'upsert', body, encoded, packed,
                            estimate + self.vector_bytes, operation_id, expected_revision)

    def submit_delete(self, doc_id, *, operation_id, expected_revision=None):
        doc_id = _integer(doc_id, 0, 2**32-2, 'document ID')
        return self._submit(doc_id, 'delete', None, None, None, 128,
                            operation_id, expected_revision)

    def _submit(self, doc, kind, body, metadata, vector, size, operation_id, expected_revision):
        if (not isinstance(operation_id, str) or not operation_id or
                len(operation_id.encode('utf-8')) > 256 or '\x00' in operation_id):
            raise ValueError('operation_id must contain 1..256 UTF-8 bytes without NUL')
        if expected_revision is not None:
            expected_revision = _integer(expected_revision, 0, 2**63-2, 'expected_revision')
        digest = hashlib.sha256(_json([doc, kind, body, metadata, expected_revision]).encode())
        digest.update(vector or b'')
        digest = digest.hexdigest()
        with self._call(), self.text._lease(True, _live_token=self._token) as c:
            c.execute('BEGIN IMMEDIATE')
            try:
                state = self._checked(c, writing=True)
                old = c.execute('SELECT digest,seq,doc_id,revision,accepted_at FROM live_operations '
                                'WHERE operation_id=?', (operation_id,)).fetchone()
                if old is not None:
                    if old[0] != digest:
                        raise LiveConflict('operation_id was already used for a different request')
                    c.execute('COMMIT')
                    return LiveReceipt(old[1], old[2], old[3], operation_id, old[4],
                                       old[1] <= state['visible_seq'])
                if state['pending'] >= self.max_pending:
                    raise LiveBackpressure('Pending journal is full; wait for publication')
                revision = c.execute('SELECT accepted_revision,accepted_exists,base_count '
                                     'FROM live_revisions WHERE doc_id=?', (doc,)).fetchone()
                old_revision = 0 if revision is None else revision[0]
                if expected_revision is not None and expected_revision != old_revision:
                    raise LiveConflict('expected_revision differs from the latest accepted revision')
                if old_revision >= 2**63-2 or state['accepted_seq'] >= 2**63-2:
                    raise LiveBackpressure('Mutation sequence exhausted')
                # Format 2 compaction preserves revisions/idempotency history,
                # but marks their old base binding with -1 and clears the old
                # overlay-presence bit. Reserve the NEW assignments only once,
                # even if further writes arrive before publication.
                first_in_base = revision is None or revision[2] == -1
                if revision is not None and revision[2] < -1:
                    raise RuntimeError('Invalid persisted base-assignment count')
                base_count = (c.execute('SELECT count(*) FROM live_base_assignments WHERE doc_id=?',
                                       (doc,)).fetchone()[0] if first_in_base else revision[2])
                new_shadows = (c.execute('SELECT count(*) FROM live_base_assignments AS a '
                    'WHERE a.doc_id=? AND NOT EXISTS (SELECT 1 FROM live_shadows AS s '
                    'WHERE s.cell=a.cell AND s.pos=a.pos)', (doc,)).fetchone()[0]
                    if first_in_base else 0)
                delta = state['accepted_delta'] + int(kind == 'upsert') - (revision[1] if revision else 0)
                shadows = state['accepted_shadows'] + new_shadows
                if delta > self.max_delta_vectors or shadows > self.max_shadow_assignments:
                    raise LiveBackpressure('Live overlay limit reached; compaction is required')
                seq, new_revision = state['accepted_seq']+1, old_revision+1
                accepted = time.time()
                c.execute('INSERT INTO live_operations VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                          (seq, operation_id, digest, doc, new_revision, accepted,
                           kind, body, metadata, vector, size))
                c.execute('INSERT INTO live_revisions VALUES (?,?,0,?,?) ON CONFLICT(doc_id) '
                          'DO UPDATE SET accepted_revision=excluded.accepted_revision, '
                          'accepted_exists=excluded.accepted_exists,base_count=excluded.base_count',
                          (doc, new_revision, int(kind == 'upsert'), base_count))
                c.execute('UPDATE live_state SET accepted_seq=?,pending=pending+1,'
                          'pending_bytes=pending_bytes+?,accepted_delta=?,accepted_shadows=? WHERE id=1',
                          (seq, size, delta, shadows))
                c.execute('COMMIT')
            except BaseException:
                if c.in_transaction:
                    c.execute('ROLLBACK')
                raise
        self._wake.set()
        return LiveReceipt(seq, doc, new_revision, operation_id, accepted, False)

    def _publish_batch(self):
        from . import _text_bmw
        with self.text._lease(True, _live_token=self._token) as c:
            c.execute('BEGIN IMMEDIATE')
            try:
                state = self._checked(c, writing=True)
                if not state['pending']:
                    c.execute('COMMIT')
                    return 0, state['visible_seq']
                self._check_binding()
                live = _text_bmw.begin_update(c)
                count = used = 0
                seq = state['visible_seq']
                delta_count, shadow_count = state['delta_vectors'], state['shadow_assignments']
                while count < self.max_batch:
                    row = c.execute('SELECT seq,doc_id,revision,kind,body,metadata,vector,payload_bytes '
                                    'FROM live_operations WHERE seq>? ORDER BY seq LIMIT 1', (seq,)).fetchone()
                    if row is None:
                        break
                    number, doc, revision, kind, body, metadata, packed, size = row
                    if count and used+size > min(self.text.batch_bytes+self.vector_bytes, 4*1024**2):
                        break
                    exists = c.execute('SELECT 1 FROM live_vectors WHERE doc_id=?', (doc,)).fetchone() is not None
                    shadow_count += c.execute('INSERT OR IGNORE INTO live_shadows '
                        'SELECT cell,pos FROM live_base_assignments WHERE doc_id=?', (doc,)).rowcount
                    _text_bmw.stage_update(c, live, doc, body if kind == 'upsert' else None)
                    if kind == 'delete':
                        c.execute('DELETE FROM documents WHERE id=?', (doc,))
                        delta_count -= int(exists)
                    else:
                        keys, ordered = json.loads(metadata)
                        # Identical text avoids a redundant FTS delete/insert.
                        c.execute('INSERT INTO documents(id,body) VALUES (?,?) ON CONFLICT(id) '
                                  'DO UPDATE SET body=excluded.body WHERE documents.body!=excluded.body', (doc, body))
                        c.execute('DELETE FROM metadata WHERE doc_id=?', (doc,))
                        c.executemany('INSERT INTO metadata(doc_id,key) VALUES (?,?)',
                                      ((doc, key) for key in keys))
                        if self.text._has_ordered_table:
                            c.execute('DELETE FROM ordered_values WHERE doc_id=?', (doc,))
                            c.executemany('INSERT INTO ordered_values(doc_id,field,key) VALUES (?,?,?)',
                                          ((doc, field, bytes.fromhex(key)) for field, key in ordered))
                        c.execute('INSERT INTO live_vectors VALUES (?,?) ON CONFLICT(doc_id) '
                                  'DO UPDATE SET vector=excluded.vector', (doc, packed))
                        delta_count += int(not exists)
                    c.execute('UPDATE live_revisions SET visible_revision=? WHERE doc_id=?', (revision, doc))
                    c.execute('UPDATE live_operations SET body=NULL,metadata=NULL,vector=NULL WHERE seq=?', (number,))
                    seq, count, used = number, count+1, used+size
                if not count or delta_count > self.max_delta_vectors or shadow_count > self.max_shadow_assignments:
                    raise RuntimeError('Inconsistent admitted live batch or overlay bounds')
                c.execute('UPDATE live_state SET visible_seq=?,generation=generation+1,'
                          'pending=pending-?,pending_bytes=pending_bytes-?,delta_vectors=?, '
                          'shadow_assignments=?,last_publish_at=? WHERE id=1',
                          (seq, count, used, delta_count, shadow_count, time.time()))
                self.text._commit(c, live)
                return count, seq
            except BaseException:
                if c.in_transaction:
                    c.execute('ROLLBACK')
                raise

    def publish(self):
        """Publish one finite transaction (at most max_batch); return visible seq.

        refresh() is an alias. Explicit callers may loop while stats()['pending']
        is nonzero. The worker automatically drains full batches without sleeping
        between them and drains the remaining age-triggered prefix.
        """
        with self._call():
            # Caller precondition errors must not poison an otherwise healthy
            # coordinator (e.g. an explicit publish before prepare_base()).
            # Publication must not wait for a reader slot occupied by a long
            # query. This small precondition check uses the sole writer handle.
            with self.text._lease(True, _live_token=self._token) as c:
                self._checked(c, writing=True)
            try:
                _, seq = self._publish_batch()
            except BaseException as exc:
                self._record_failure(exc)
                raise
            with self._condition:
                self._condition.notify_all()
            return seq

    refresh = publish

    def _record_failure(self, exc):
        self._failure = f'{type(exc).__name__}: {exc}'[:2048]
        self._stop.set()
        with self._condition:
            self._condition.notify_all()
        try:
            with self.text._lease(True, _live_token=self._token) as c:
                c.execute('UPDATE live_state SET error=? WHERE id=1', (self._failure,))
        except Exception:
            pass  # Keep the process-local failure even when the disk is unavailable.

    def _run(self):
        self._worker_native_id = threading.get_native_id()
        draining = False
        while not self._stop.is_set():
            try:
                # A saturated reader pool must not stall the publication timer.
                with self._call(), self.text._lease(True, _live_token=self._token) as c:
                    state = self._status(c)
                if not state['base_ready'] or not state['pending']:
                    draining = False
                    delay = self.refresh_interval
                elif draining or state['pending'] >= self.max_batch or state['oldest_pending_age'] >= self.refresh_interval:
                    self.publish()
                    draining = True
                    continue
                else:
                    delay = max(0.01, self.refresh_interval-state['oldest_pending_age'])
                self._wake.wait(delay)
                self._wake.clear()
            except Exception as exc:
                if not self._stop.is_set():
                    self._record_failure(exc)
                return

    def wait_visible(self, seq, timeout=None):
        """Return True once published, False on timeout; raise on failure/close."""
        seq = _integer(seq, 0, 2**63-2, 'sequence')
        if timeout is not None and (not math.isfinite(timeout) or timeout < 0):
            raise ValueError('timeout must be finite and nonnegative')
        deadline = None if timeout is None else time.monotonic()+timeout
        while True:
            with self._call(), self.text._lease() as c:
                state = self._checked(c, ready=False)
                if seq > state['accepted_seq']:
                    raise ValueError('sequence has not been accepted')
                if state['visible_seq'] >= seq:
                    return True
                if state['error'] or self._failure:
                    raise RuntimeError('Live publication failed: ' + str(state['error'] or self._failure))
            with self._condition:
                if self._closed:
                    raise RuntimeError('LiveHybridIndex is closed')
                remaining = None if deadline is None else deadline-time.monotonic()
                if remaining is not None and remaining <= 0:
                    return False
                # Periodic check also observes a durable commit after ambiguous
                # notification loss; no condition is held while acquiring SQL.
                self._condition.wait(min(0.2, remaining) if remaining is not None else 0.2)

    def _status(self, c):
        state = self._checked(c, ready=False)
        first = c.execute('SELECT accepted_at FROM live_operations WHERE seq>? '
                          'ORDER BY seq LIMIT 1', (state['visible_seq'],)).fetchone()
        state['oldest_pending_age'] = max(0.0, time.time()-first[0]) if first else 0.0
        state['base_ready'] = bool(state.pop('ready'))
        state['error'] = state['error'] or self._failure
        return state

    def stats(self):
        with self._call(), self.text._lease() as c:
            state = self._status(c)
        with self._condition:
            active, waiting = self._active_queries, len(self._query_waiters)
        return dict(state, worker_native_id=self._worker_native_id,
                    refresh_interval=self.refresh_interval, max_pending=self.max_pending,
                    max_batch=self.max_batch, max_delta_vectors=self.max_delta_vectors,
                    max_shadow_assignments=self.max_shadow_assignments,
                    shadow_buffer_bytes=state['shadow_assignments']*8,
                    query_sessions=self.query_sessions, active_query_sessions=active,
                    waiting_queries=waiting,
                    max_concurrent_shadow_buffer_bytes=self.query_sessions*self.max_shadow_assignments*8)

    def search(self, vector, text, *, top_k=10, rank_window=100, lexical_window=None,
               where=None, rank_constant=60, mode='any', backend='auto'):
        """Search one pinned publication; all branches use the same snapshot."""
        started = time.perf_counter()
        with self._call(), self._query_session() as (query, wait), self.text._lease() as c:
            return self._search_snapshot(c, query, wait, vector, text, top_k=top_k,
                rank_window=rank_window, lexical_window=lexical_window, where=where,
                rank_constant=rank_constant, mode=mode, backend=backend, _started=started)

    def _search_snapshot(self, c, query, session_wait_ms, vector, text, *, top_k=10, rank_window=100, lexical_window=None,
               where=None, rank_constant=60, mode='any', backend='auto', lexical_result=None, _started=None):
        """One pinned SQLite snapshot, global BM25, merged cosine, then RRF.

        Old base assignments are excluded BEFORE the prefix pool, even when the
        modified vector would no longer match the immutable metadata column.
        The delta is exactly scored using the same query normalization/f16 kernel.
        Raw lexical and merged dense branch results are included for auditing.
        """
        top_k = _integer(top_k, 1, _MAX_RESULTS, 'top_k')
        rank_window = _integer(rank_window, top_k, min(_MAX_RESULTS, self.vector_query.rerank), 'rank_window')
        lexical_window = rank_window if lexical_window is None else _integer(lexical_window, top_k, _MAX_RESULTS, 'lexical_window')
        rank_constant = _integer(rank_constant, 1, 1000000, 'rank_constant')
        started = time.perf_counter() if _started is None else _started
        self._check_binding(query)
        state = self._checked(c)
        lexical, lexical_scores, lexical_stats = (self.text._search(c, text, lexical_window, where, mode, backend)
            if lexical_result is None else lexical_result)
        shadow = array('Q', [0]) * state['shadow_assignments']
        if shadow.itemsize != 8:
            raise RuntimeError('The native exclusion ABI requires uint64')
        count = 0
        for cell, pos in c.execute('SELECT cell,pos FROM live_shadows ORDER BY cell,pos'):
            if count >= len(shadow):
                raise RuntimeError('Corrupt shadow count')
            shadow[count] = (cell << 32) | pos
            count += 1
        if count != len(shadow):
            raise RuntimeError('Corrupt shadow count')
        base_ids, base_scores, vector_stats = query.search(
            vector, top_k=rank_window, where=where, excl_assignments=shadow)
        heap = []
        for doc, score in zip(base_ids, base_scores):
            heapq.heappush(heap, (float(score), -int(doc)))
        delta_started = time.perf_counter()
        suffix, params = self.text._where(where)
        # INTEGER PRIMARY KEY makes postings.rowid exactly doc_id. The
        # filter compiler needs only that identity, not document bodies.
        # Keeping live_vectors as the sole outer table prevents SQLite from
        # scanning the immutable corpus even when the delta is empty.
        cursor = c.execute('SELECT postings.doc_id,postings.vector '
                           'FROM live_vectors AS postings WHERE 1' + suffix, params)
        delta_scored = 0
        while True:
            rows = cursor.fetchmany(256)
            if not rows:
                break
            scores = query.score_f16_batch(vector, b''.join(row[1] for row in rows))
            if len(scores) != len(rows):
                raise RuntimeError('Invalid vector scoring result count')
            for (doc, _), score in zip(rows, scores):
                score = float(score)
                if not math.isfinite(score):
                    raise RuntimeError('Non-finite vector score')
                item = (score, -doc)
                if len(heap) < rank_window:
                    heapq.heappush(heap, item)
                elif item > heap[0]:
                    heapq.heapreplace(heap, item)
            delta_scored += len(rows)
            if delta_scored > self.max_delta_vectors:
                raise RuntimeError('Corrupt delta vector count')
        dense = sorted(heap, key=lambda item: (-item[0], -item[1]))
        dense_ids, dense_scores = [-item[1] for item in dense], [item[0] for item in dense]
        ids, scores = reciprocal_rank_fusion((lexical, dense_ids), top_k=top_k,
                                             rank_constant=rank_constant)
        self._check_binding(query)
        return ids, scores, dict(total_ms=(time.perf_counter()-started)*1000,
            session_wait_ms=session_wait_ms, query_sessions=self.query_sessions,
            text=lexical_stats, vector=vector_stats, generation=state['generation'],
            visible_seq=state['visible_seq'], accepted_seq=state['accepted_seq'],
            lexical_ids=list(lexical), lexical_scores=list(lexical_scores),
            dense_ids=dense_ids, dense_scores=dense_scores,
            delta_scored=delta_scored, delta_ms=(time.perf_counter()-delta_started)*1000,
            shadow_assignments=count, shadow_buffer_bytes=count*8,
            lexical_candidates=len(lexical), vector_candidates=len(dense),
            rank_window=rank_window, lexical_window=lexical_window, rank_constant=rank_constant)

    hybrid_search = search

    def close(self):
        with self._condition:
            if self._closed:
                return
            self._closed = True
            self._stop.set()
            self._wake.set()
            self._condition.notify_all()
        if self._worker is not None:
            self._worker.join()
        with self._condition:
            while self._active:
                self._condition.wait()
        session_error = self._close_query_sessions()
        if self.text._live_token is self._token:
            self.text._live_token = None
        self._file_lock.close()
        if session_error is not None:
            raise session_error

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
