"""Experimental disk-backed lexical retrieval and bounded hybrid fusion.

SQLite FTS5 supplies canonical BM25 and compressed positional postings. An
incrementally maintained Block-Max WAND projection accelerates top-k retrieval.
Page-cache budgets are per TextIndex instance,
shared across its fixed connection pool. They are cache targets, not an RSS or
OS page-cache limit: enforce a cgroup when a total-memory bound is required.
"""
from __future__ import annotations

from contextlib import contextmanager
from collections.abc import Mapping
from pathlib import Path
import json
import operator
import queue
import re
import sqlite3
import threading
import time
from types import MappingProxyType

from .metatypes import FloatSpec, compile_where, encode_meta
from . import _ordered_meta

_APPLICATION_ID = 0x46444254
_SCHEMA_VERSION = 1
_ORDERED_SCHEMA_VERSION = 2
_MAX_RESULTS = 10_000
_MAX_FILTER_IDS = 100_000
_FIELD = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")


class TextBatchError(RuntimeError):
    """Known committed prefix; after I/O errors reopen and reconcile stable IDs."""
    def __init__(self, committed):
        self.committed = committed
        super().__init__(f"Text ingestion failed after {committed} committed documents")


class TextFilterTooBroad(ValueError):
    """The exact allowed-ID set exceeds the explicitly configured bridge limit."""


def _integer(value, low, high, name):
    if isinstance(value, bool):
        raise ValueError(f"Invalid {name}")
    value = operator.index(value)
    if not low <= value <= high:
        raise ValueError(f"{name} must be in {low}..{high}")
    return value


def _fields(obj):
    if not isinstance(obj, dict) or len(obj) > 32:
        raise ValueError("Metadata/where must be an object with at most 32 fields")
    if any(not isinstance(k, str) or not _FIELD.fullmatch(k) for k in obj):
        raise ValueError("Invalid metadata field")


def _match(text, mode):
    if not isinstance(text, str) or len(text) > 4096 or "\x00" in text:
        raise ValueError("Query must be a string of at most 4096 characters without NUL")
    if mode not in ("any", "all"):
        raise ValueError("mode must be 'any' or 'all'")
    # The public API accepts literal words, never interpolated FTS expressions.
    words = list(dict.fromkeys(re.findall(r"[^\W_]+", text, flags=re.UNICODE)))
    if len(words) > 64:
        raise ValueError("At most 64 distinct query words are supported")
    return (" OR " if mode == "any" else " AND ").join('"' + w + '"' for w in words)


def reciprocal_rank_fusion(rankings, *, top_k=10, rank_constant=60):
    """Fuse ordered ID lists. Repeated IDs within one list count only once."""
    top_k = _integer(top_k, 1, _MAX_RESULTS, "top_k")
    rank_constant = _integer(rank_constant, 1, 1_000_000, "rank_constant")
    totals = {}
    for source, ranking in enumerate(rankings):
        if source >= 16:
            raise ValueError("At most 16 rankings may be fused")
        seen = set()
        for rank, doc_id in enumerate(ranking, 1):
            if rank > _MAX_RESULTS:
                raise ValueError("Each ranking is limited to 10000 candidates")
            doc_id = _integer(doc_id, 0, 2**32 - 2, "document ID")
            if doc_id not in seen:
                totals[doc_id] = totals.get(doc_id, 0.0) + 1.0 / (rank_constant + rank)
                seen.add(doc_id)
    ranked = sorted(totals, key=lambda i: (-totals[i], i))[:top_k]
    return ranked, [totals[i] for i in ranked]


class TextIndex:
    """Persistent text + metadata, independent of vector-cell topology.

    IDs must be stable uint32 document IDs. upsert_batch consumes an iterable of
    (id, text, metadata) triples in bounded transactions. Text and metadata are
    atomic together. Vector writes are a SEPARATE transaction: the application
    must synchronize both stores and pause cross-store writes for a coherent
    hybrid snapshot. No automatic attachment to AnchorIndex is implied.

    ordered_fields declares exact int64, float64 or UTC timestamp fields, using
    comparison dictionaries (gt/gte/lt/lte/eq/range) rather than legacy encoded
    metadata buckets. Declarations persist; changing them requires an empty
    index. Enabling this schema marks version 2, which older writers reject on
    open. Stop older-version processes before migration. Current handles detect
    a later schema change and require reopening.

    native_library explicitly selects a precompiled SQLite BMW extension.
    With it, auto prefers native BMW for a valid projection, falling back to
    FTS5 for unsupported queries. No code is compiled during a search.
    """
    def __init__(self, path, *, cache_bytes=128 * 1024**2, readers=4,
                 batch_bytes=1024**2, max_document_bytes=1024**2,
                 float_specs=None, ordered_fields=None, native_library=None):
        readers = _integer(readers, 1, 16, "readers")
        cache_bytes = _integer(cache_bytes, (readers + 1) * 64 * 1024,
                               2**31, "cache_bytes")
        self.batch_bytes = _integer(batch_bytes, 4096, 64 * 1024**2, "batch_bytes")
        self.max_document_bytes = _integer(max_document_bytes, 1, self.batch_bytes,
                                           "max_document_bytes")
        self.path = Path(path).resolve()
        self.native_library = None if native_library is None else str(Path(native_library).resolve())
        if self.native_library is not None and not Path(self.native_library).is_file():
            raise FileNotFoundError(self.native_library)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.readers = readers
        self.cache_per_connection_kib = cache_bytes // ((readers + 1) * 1024)
        self.cache_bytes = self.cache_per_connection_kib * 1024 * (readers + 1)
        self._condition = threading.Condition()
        self._active = 0
        self._closed = False
        self._writer_lock = threading.Lock()
        self._connections = []
        self._pool = queue.Queue(maxsize=readers)
        self._writer = None
        self._live_token = None
        try:
            self._writer = self._connect(False)
            self._initialize(float_specs, ordered_fields)
            self._writer.execute("PRAGMA journal_mode=WAL")
            self._writer.execute("PRAGMA synchronous=FULL")
            self._writer.execute("PRAGMA wal_autocheckpoint=1024")
            for _ in range(readers):
                self._pool.put(self._connect(True))
        except BaseException:
            for conn in self._connections:
                conn.close()
            self._closed = True
            raise

    def _connect(self, readonly):
        target = self.path.as_uri() + ("?mode=ro" if readonly else "?mode=rwc")
        conn = sqlite3.connect(target, uri=True, isolation_level=None,
                               check_same_thread=False, timeout=30,
                               cached_statements=16 if readonly else 64)
        # Prepared VM programs are NOT included in PRAGMA cache_size. Wide
        # metadata predicates otherwise retain many MiB per SQL shape and per
        # reader, even after page-cache eviction. Keep their count bounded too.
        self._connections.append(conn)
        conn.execute(f"PRAGMA cache_size=-{self.cache_per_connection_kib}")
        conn.execute("PRAGMA mmap_size=0")
        conn.execute("PRAGMA temp_store=FILE")
        conn.execute("PRAGMA cache_spill=ON")
        conn.execute("PRAGMA foreign_keys=ON")
        if readonly and self.native_library is not None:
            from . import _text_bmw_native
            _text_bmw_native.install(conn, self.native_library)
        return conn

    def _initialize(self, specs, ordered_fields):
        declared = None if ordered_fields is None else _ordered_meta.schema(ordered_fields)
        c = self._writer
        c.execute("BEGIN IMMEDIATE")
        try:
            application = c.execute("PRAGMA application_id").fetchone()[0]
            version = c.execute("PRAGMA user_version").fetchone()[0]
            if application == 0 and version == 0:
                if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1").fetchone():
                    raise ValueError("Refusing to use an unrelated SQLite database")
                normalized = {k: _integer(v.decimals, 0, 12, "decimals")
                              for k, v in (specs or {}).items()}
                c.execute("CREATE TABLE config (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID")
                c.execute("INSERT INTO config VALUES ('float_specs', ?)", (json.dumps(normalized),))
                c.execute("INSERT INTO config VALUES ('generation', '0')")
                c.execute("CREATE TABLE documents (id INTEGER PRIMARY KEY, body TEXT NOT NULL)")
                c.execute("CREATE TABLE metadata (doc_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE, key TEXT NOT NULL, PRIMARY KEY(doc_id,key)) WITHOUT ROWID")
                c.execute("CREATE INDEX metadata_by_key ON metadata(key,doc_id)")
                c.execute("CREATE VIRTUAL TABLE postings USING fts5(body, content='documents', content_rowid='id', tokenize='unicode61 remove_diacritics 2')")
                c.execute("CREATE TRIGGER documents_ai AFTER INSERT ON documents BEGIN INSERT INTO postings(rowid,body) VALUES (new.id,new.body); END")
                c.execute("CREATE TRIGGER documents_ad AFTER DELETE ON documents BEGIN INSERT INTO postings(postings,rowid,body) VALUES ('delete',old.id,old.body); END")
                c.execute("CREATE TRIGGER documents_au AFTER UPDATE ON documents BEGIN INSERT INTO postings(postings,rowid,body) VALUES ('delete',old.id,old.body); INSERT INTO postings(rowid,body) VALUES (new.id,new.body); END")
                c.execute(f"PRAGMA application_id={_APPLICATION_ID}")
                c.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
            elif application != _APPLICATION_ID or version not in (_SCHEMA_VERSION, _ORDERED_SCHEMA_VERSION):
                raise ValueError("Unsupported text index format")
            saved = json.loads(c.execute("SELECT value FROM config WHERE key='float_specs'").fetchone()[0])
            if specs is not None and {k: v.decimals for k, v in specs.items()} != saved:
                raise ValueError("FloatSpec differs from the saved text index")
            self.float_specs = {k: FloatSpec(v) for k, v in saved.items()}
            stored = c.execute("SELECT value FROM config WHERE key='ordered_fields'").fetchone()
            if version == _ORDERED_SCHEMA_VERSION and stored is None:
                raise ValueError('Missing ordered metadata schema')
            if version == _ORDERED_SCHEMA_VERSION and not c.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ordered_values'").fetchone():
                raise ValueError('Missing ordered metadata storage')
            if version == _SCHEMA_VERSION and stored is not None:
                raise ValueError('Ordered metadata requires schema version 2')
            ordered = {} if stored is None else _ordered_meta.schema(json.loads(stored[0]))
            requested = ordered if declared is None else declared
            if set(requested) & set(saved):
                raise ValueError('ordered_fields conflicts with FloatSpec')
            if requested != ordered:
                if c.execute("SELECT 1 FROM config WHERE key='live_hybrid_owner'").fetchone():
                    raise RuntimeError('Ordered schema is managed by LiveHybridIndex')
                if c.execute('SELECT 1 FROM documents LIMIT 1').fetchone():
                    raise ValueError('ordered_fields may change only on an empty text index')
                ordered = requested
                c.execute("INSERT INTO config(key,value) VALUES ('ordered_fields',?) "
                          "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                          (json.dumps(ordered, sort_keys=True),))
                c.execute(f'PRAGMA user_version={_ORDERED_SCHEMA_VERSION}')
                stored = (json.dumps(ordered, sort_keys=True),)
            self._has_ordered_table = stored is not None
            if self._has_ordered_table:
                c.execute('CREATE TABLE IF NOT EXISTS ordered_values ('
                          'doc_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE, '
                          'field TEXT NOT NULL, key BLOB NOT NULL '
                          'CHECK(typeof(key)=\'blob\' AND length(key)=8), '
                          'PRIMARY KEY(doc_id,field)) WITHOUT ROWID')
            self.ordered_fields = MappingProxyType(ordered)
            self._ordered_schema = None if stored is None else stored[0]
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise

    def _check_ordered_schema(self, c):
        """An already-open handle must not silently use a changed empty schema."""
        row = c.execute("SELECT value FROM config WHERE key='ordered_fields'").fetchone()
        current = None if row is None else row[0]
        if current != self._ordered_schema:
            raise RuntimeError('Ordered metadata schema changed; reopen TextIndex')

    @contextmanager
    def _lease(self, writing=False, *, _live_token=None):
        with self._condition:
            if self._closed:
                raise RuntimeError("TextIndex is closed")
            self._active += 1
        conn = None
        try:
            if writing:
                with self._writer_lock:
                    # The coordinator holds EX for its lifetime. Older open
                    # handles must not slip a write between marker check and
                    # BEGIN; SH spans the complete normal writer lease.
                    if _live_token is not None and _live_token is self._live_token:
                        yield self._writer
                    else:
                        with self._ordinary_write_access():
                            yield self._writer
            else:
                conn = self._pool.get()
                conn.execute("BEGIN")
                try:
                    yield conn
                finally:
                    conn.execute("ROLLBACK")
        finally:
            if conn is not None:
                self._pool.put(conn)
            with self._condition:
                self._active -= 1
                self._condition.notify_all()

    @contextmanager
    def _ordinary_write_access(self):
        lock = None
        try:
            try:
                import fcntl
            except ImportError:
                fcntl = None
            if fcntl is not None:
                lock = open(str(self.path) + '.live.lock', 'a+b')
                try:
                    fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise RuntimeError('TextIndex writes are managed by LiveHybridIndex') from None
            if self._writer.execute("SELECT 1 FROM config WHERE key='live_hybrid_owner'").fetchone():
                raise RuntimeError('TextIndex writes are managed by LiveHybridIndex')
            yield
        finally:
            if lock is not None:
                lock.close()

    def _document(self, item):
        doc_id, text, metadata = item
        doc_id = _integer(doc_id, 0, 2**32 - 2, "document ID")
        if not isinstance(text, str) or len(text) > self.max_document_bytes or "\x00" in text:
            raise ValueError("Invalid or oversized document text")
        text_bytes = len(text.encode("utf-8"))
        if text_bytes > self.max_document_bytes:
            raise ValueError("Document exceeds max_document_bytes")
        metadata = {} if metadata is None else metadata
        _fields(metadata)
        if any(isinstance(v, (list, tuple)) and len(v) > 256 for v in metadata.values()):
            raise ValueError("Too many metadata values")
        ordinary = {field: value for field, value in metadata.items() if field not in self.ordered_fields}
        ordered = [(field, _ordered_meta.key(value, self.ordered_fields[field]))
                   for field, value in metadata.items() if field in self.ordered_fields and value is not None]
        for field, value in ordinary.items():
            values = value if isinstance(value, (list, tuple)) else (value,)
            if any(isinstance(v, str) and len(v) + len(field) >= 256 for v in values):
                raise ValueError("Metadata string exceeds native key limit")
        keys = sorted(set(encode_meta(ordinary, self.float_specs)))
        if len(keys) > 256 or any(not 0 < len(k.encode()) < 256 or any(ord(x) < 32 or ord(x) == 127 for x in k) for k in keys):
            raise ValueError("Metadata exceeds native limits")
        size = text_bytes + sum(len(k.encode()) for k in keys) + sum(len(f.encode()) + 8 for f, _ in ordered) + 256
        if size > self.batch_bytes:
            raise ValueError("Document plus metadata exceeds batch_bytes")
        return doc_id, text, keys, ordered, size

    def upsert(self, doc_id, text, metadata=None):
        return self.upsert_batch([(doc_id, text, metadata)])

    def upsert_batch(self, documents):
        """Commit a durable prefix in bounded batches; never materialize the iterable."""
        committed = 0
        with self._lease(True) as c:
            count = size = 0
            live = None
            from . import _text_bmw
            try:
                for item in documents:
                    doc_id, text, keys, ordered, estimate = self._document(item)
                    if count and (size + estimate > self.batch_bytes or count >= 256):
                        self._commit(c, live)
                        committed += count
                        count = size = 0
                    if count == 0:
                        c.execute("BEGIN IMMEDIATE")
                        self._check_ordered_schema(c)
                        live = _text_bmw.begin_update(c)
                    _text_bmw.stage_update(c, live, doc_id, text)
                    c.execute("INSERT INTO documents(id,body) VALUES (?,?) ON CONFLICT(id) DO UPDATE SET body=excluded.body", (doc_id, text))
                    c.execute("DELETE FROM metadata WHERE doc_id=?", (doc_id,))
                    c.executemany("INSERT INTO metadata(doc_id,key) VALUES (?,?)", ((doc_id, key) for key in keys))
                    if self._has_ordered_table:
                        c.execute('DELETE FROM ordered_values WHERE doc_id=?', (doc_id,))
                        c.executemany('INSERT INTO ordered_values(doc_id,field,key) VALUES (?,?,?)',
                                      ((doc_id, field, key) for field, key in ordered))
                    count += 1
                    size += estimate
                if count:
                    self._commit(c, live)
                    committed += count
                return committed
            except Exception as exc:
                if c.in_transaction:
                    c.execute("ROLLBACK")
                raise TextBatchError(committed) from exc
            except BaseException:
                if c.in_transaction:
                    c.execute("ROLLBACK")
                raise

    @staticmethod
    def _commit(c, live=None):
        if live is not None:
            from . import _text_bmw
            _text_bmw.finish_update(c, live)
        c.execute("UPDATE config SET value=CAST(value AS INTEGER)+1 WHERE key='generation'")
        c.execute("COMMIT")

    def delete(self, doc_id):
        doc_id = _integer(doc_id, 0, 2**32 - 2, "document ID")
        with self._lease(True) as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                self._check_ordered_schema(c)
                from . import _text_bmw
                live = _text_bmw.begin_update(c)
                _text_bmw.stage_update(c, live, doc_id, None)
                changed = c.execute("DELETE FROM documents WHERE id=?", (doc_id,)).rowcount
                self._commit(c, live)
                return bool(changed)
            except BaseException:
                c.execute("ROLLBACK")
                raise

    def _where(self, where):
        suffix, params, _ = self._where_plan(where)
        return suffix, params

    def _where_plan(self, where):
        """Compile candidate predicates and independently enumerable AND groups.

        All statements share the same parameter array. Numbered placeholders
        let each stream bind its own slice without copying or reinterpreting
        values. Streams may contain duplicates; the native set deduplicates.
        """
        if where is None:
            return "", [], []
        _fields(where)
        ordinary = {field: value for field, value in where.items() if field not in self.ordered_fields}
        for field, condition in ordinary.items():
            if not isinstance(condition, Mapping):
                continue
            if set(condition) == {'eq'}:
                value = condition['eq']
                if isinstance(value, (Mapping, list, tuple)):
                    raise ValueError('Category eq requires one scalar value')
                ordinary[field] = value
            elif set(condition) == {'in'}:
                values = condition['in']
                if not isinstance(values, (list, tuple)):
                    raise ValueError('Category in requires a list')
                ordinary[field] = list(values)
            elif set(condition) == {'exists'} and condition['exists'] is True:
                ordinary[field] = ('exists',)
            else:
                raise ValueError('Undeclared ordered fields support only category eq, in and exists=True')
        for condition in ordinary.values():
            if isinstance(condition, (list, tuple)) and len(condition) > 256:
                raise ValueError("Too many filter values")
            if isinstance(condition, tuple) and condition and condition[0] == 're':
                raise ValueError("Text metadata regex is not supported")
        keys, groups = compile_where(ordinary, float_specs=self.float_specs)
        if len(keys) > 4096:
            raise ValueError("Filter exceeds 4096 encoded keys")
        if any("\x00" in key for key in keys):
            raise ValueError("Filter contains a NUL byte")
        clauses, streams, offset = [], [], 0
        for length in groups:
            if length == 0:
                clauses.append("0")
                streams.append("SELECT doc_id FROM metadata WHERE 0")
            else:
                # A wide range can expand to thousands of encoded keys, while
                # each document has at most 256 metadata keys. For large sets,
                # scan this document's keys and test membership instead of doing
                # a separate B-tree lookup for every query key. Unary + disables
                # using key as an index constraint, without changing its value
                # (both stored keys and bound values are strings).
                column = '+m.key' if length > 16 else 'm.key'
                clauses.append("EXISTS (SELECT 1 FROM metadata AS m WHERE m.doc_id=postings.rowid AND " + column + " IN (" + ",".join("?" for _ in range(length)) + "))")
                streams.append('SELECT doc_id FROM metadata INDEXED BY metadata_by_key WHERE key IN (' +
                               ','.join('?' + str(i + 1) for i in range(offset, offset + length)) + ')')
            offset += length
        params = list(keys)
        for field, condition in where.items():
            if field in self.ordered_fields:
                clause, values = _ordered_meta.sql_clause(field, self.ordered_fields[field], condition)
                clauses.append(clause)
                stream, stream_values = _ordered_meta.sql_clause(
                    field, self.ordered_fields[field], condition, enumerate_ids=True)
                assert stream_values == values
                # SQL is generated above; neither names nor values contain SQL.
                pieces = stream.split('?')
                stream = pieces[0] + ''.join('?' + str(len(params) + i) + part
                                            for i, part in enumerate(pieces[1:], 1))
                streams.append(stream)
                params.extend(values)
        if len(params) > 4096:
            raise ValueError('Filter exceeds 4096 total metadata parameters')
        return (" AND " + " AND ".join(clauses)) if clauses else "", params, streams

    def _search(self, c, text, top_k, where, mode, backend="auto"):
        top_k = _integer(top_k, 1, _MAX_RESULTS, "top_k")
        expression = _match(text, mode)
        started = time.perf_counter()
        suffix, params, filter_streams = self._where_plan(where)
        # Reading generation also fixes the SQLite snapshot for hybrid calls.
        generation = int(c.execute("SELECT value FROM config WHERE key='generation'").fetchone()[0])
        self._check_ordered_schema(c)
        if backend not in ("auto", "fts5", "block-max-wand", "block-max-wand-native"):
            raise ValueError("backend must be auto, fts5, block-max-wand, or block-max-wand-native")
        native = backend == 'block-max-wand-native' or (backend == 'auto' and self.native_library is not None)
        if native and self.native_library is None:
            raise RuntimeError('Native Block-Max WAND requires native_library')
        reason = None
        if backend != "fts5":
            from . import _text_bmw
            snapshot = _text_bmw.state(c)
            if snapshot and snapshot.get('format') in _text_bmw.READ_FORMATS and snapshot['generation'] == generation:
                if backend == "auto" and not native and _text_bmw.prefer_fts5(c, expression, mode):
                    reason = "small_posting_lists"
                else:
                    try:
                        if native:
                            from . import _text_bmw_native
                            accelerated = _text_bmw_native.search(c, expression, mode, top_k, suffix, params, snapshot,
                                                                 library=self.native_library,
                                                                 filter_streams=filter_streams)
                        else:
                            accelerated = _text_bmw.search(c, expression, mode, top_k, suffix, params, snapshot)
                    except _text_bmw.ProjectionUnavailable as exc:
                        reason = str(exc)
                    else:
                        if accelerated is not None:
                            ids, scores, counters = accelerated
                            return ids, scores, dict(text_ms=(time.perf_counter()-started)*1000,
                                generation=generation, backend="block-max-wand-native" if native else "block-max-wand",
                                results=len(ids), **counters)
                        reason = "query_requires_positions"
            else:
                reason = "projection_missing_or_stale"
            if backend in ("block-max-wand", "block-max-wand-native"):
                raise RuntimeError("Block-Max WAND unavailable: " + reason)
        hits = [] if not expression else c.execute(
            "SELECT rowid,-rank FROM postings WHERE postings MATCH ?" + suffix +
            " ORDER BY rank,rowid LIMIT ?", [expression, *params, top_k]).fetchall()
        return ([r[0] for r in hits], [r[1] for r in hits],
                dict(text_ms=(time.perf_counter()-started)*1000, generation=generation,
                     backend="sqlite-fts5-bm25", results=len(hits), fallback_reason=reason))

    def search(self, text, *, top_k=10, where=None, mode="any", backend="auto"):
        """BM25 top-k AFTER metadata filtering; literal words, OR by default."""
        with self._lease() as c:
            return self._search(c, text, top_k, where, mode, backend)

    def build_ordered_index(self):
        """Explicitly build the covering index used by ordered eligibility scans.

        Return True when created, False when the exact index already exists.
        This physical index is maintained by SQLite on later upserts/deletes.
        Construction serializes writers; WAL readers retain their snapshots.
        It does not change format version, logical generation or the BMW state.
        No search or open operation calls this potentially expensive build.
        """
        name = 'ordered_values_by_range'
        with self._lease(True) as c:
            c.execute('BEGIN IMMEDIATE')
            try:
                self._check_ordered_schema(c)
                table = c.execute("SELECT 1 FROM main.sqlite_master "
                                  "WHERE type='table' AND name='ordered_values'").fetchone()
                if not self.ordered_fields or not self._has_ordered_table or table is None:
                    raise ValueError('Building an ordered index requires declared ordered_fields and their storage')
                existing = c.execute('SELECT type,tbl_name FROM main.sqlite_master '
                                     'WHERE name=? COLLATE NOCASE', (name,)).fetchall()
                if existing:
                    listing = [row for row in c.execute('PRAGMA main.index_list(ordered_values)')
                               if row[1].casefold() == name]
                    columns = c.execute('PRAGMA main.index_xinfo(ordered_values_by_range)').fetchall()
                    keys = [(row[2], row[3], row[4]) for row in columns if row[5]]
                    if (existing != [('index', 'ordered_values')] or len(listing) != 1
                            or listing[0][2:] != (0, 'c', 0)
                            or keys != [('field', 0, 'BINARY'), ('key', 0, 'BINARY'), ('doc_id', 0, 'BINARY')]):
                        raise ValueError('Conflicting ordered_values_by_range object or index definition')
                    created = False
                else:
                    c.execute('CREATE INDEX main.ordered_values_by_range '
                              'ON ordered_values(field,key,doc_id)')
                    created = True
                # Physical access-path change only: _commit would incorrectly
                # advance generation and make the current BMW projection stale.
                c.execute('COMMIT')
                return created
            except BaseException:
                if c.in_transaction:
                    c.execute('ROLLBACK')
                raise

    def rebuild_block_max(self, *, block_size=128, progress=None):
        """Build and atomically publish derived bounds for the current generation.

        Writers wait for this build; WAL readers may continue on their previous
        snapshot. Once enabled, later API mutations update only touched blocks
        and publish corpus statistics in the same transaction. Existing format-2
        projections need this one-time migration before incremental maintenance.
        """
        block_size = _integer(block_size, 16, 1024, "block_size")
        from . import _text_bmw
        with self._lease(True) as c:
            return _text_bmw.rebuild(c, None, block_size, progress)

    def upgrade_block_max(self):
        """Move existing format-3 partial blocks into compact mutable tails.

        No retokenization/full posting rebuild; automatically done on the first
        write if omitted. Readers keep their previous complete snapshot.
        """
        from . import _text_bmw
        with self._lease(True) as c:
            return _text_bmw.upgrade(c)

    def hybrid_search(self, vector_query, vector, text, *, top_k=10,
                      rank_window=100, lexical_window=None, where=None, rank_constant=60):
        """Independent lexical/vector retrieval then RRF, both prefiltered.

        The caller must keep IDs/metadata/deletions synchronized and serialize
        cross-store writes for the duration of this call. The vector engine's
        own metadata filters are used; text is NOT an obligatory predicate.
        If the vector wrapper specifies expected_text_generation, a mismatch
        fails before vector search. Ordered metadata declarations must agree.
        lexical_window defaults to rank_window; it may be tuned independently
        of the vector rerank capacity, between top_k and 10000.
        """
        top_k = _integer(top_k, 1, _MAX_RESULTS, "top_k")
        rank_window = _integer(rank_window, top_k, min(_MAX_RESULTS, vector_query.rerank), "rank_window")
        lexical_window = rank_window if lexical_window is None else _integer(lexical_window, top_k, _MAX_RESULTS, "lexical_window")
        rank_constant = _integer(rank_constant, 1, 1_000_000, "rank_constant")
        if {k: v.decimals for k, v in self.float_specs.items()} != {k: v.decimals for k, v in vector_query.index.float_specs.items()}:
            raise ValueError("Text/vector FloatSpec must agree")
        vector_ordered = getattr(vector_query.index, 'ordered_fields', None)
        if self.ordered_fields and (vector_ordered is None or dict(vector_ordered) != dict(self.ordered_fields)):
            raise ValueError('Text/vector ordered metadata declarations must agree')
        started = time.perf_counter()
        with self._lease() as c:
            lexical, _, text_stats = self._search(c, text, lexical_window, where, "any")
            expected_generation = getattr(vector_query, 'expected_text_generation', None)
            if expected_generation is not None and text_stats['generation'] != expected_generation:
                raise RuntimeError('Text generation differs from the immutable vector snapshot')
            vectors, _, vector_stats = vector_query.search(vector, top_k=rank_window, where=where)
            ids, scores = reciprocal_rank_fusion((lexical, vectors), top_k=top_k, rank_constant=rank_constant)
        return ids, scores, dict(total_ms=(time.perf_counter()-started)*1000,
                                text=text_stats, vector=vector_stats,
                                lexical_candidates=len(lexical), vector_candidates=len(vectors),
                                rank_window=rank_window, lexical_window=lexical_window,
                                rank_constant=rank_constant)

    def search_filtered_vectors(self, vector_query, vector, text, *, top_k=10,
                                where=None, mode="all", max_filter_ids=10_000):
        """Exact text/metadata predicate BEFORE vector admission, for selective filters.

        Refuses broad predicates before vector search instead of truncating or
        allocating an unbounded allowed-ID set. Not the hybrid/RRF operation.
        """
        limit = _integer(max_filter_ids, 1, _MAX_FILTER_IDS, "max_filter_ids")
        expression = _match(text, mode)
        if not expression:
            raise ValueError("A mandatory text predicate must contain words")
        suffix, params = self._where(where)
        with self._lease() as c:
            self._check_ordered_schema(c)
            rows = c.execute("SELECT rowid FROM postings WHERE postings MATCH ?" + suffix +
                             " ORDER BY rowid LIMIT ?", [expression, *params, limit + 1]).fetchall()
            if len(rows) > limit:
                raise TextFilterTooBroad(f"Text filter exceeds {limit} IDs; no results were truncated")
            ids, scores, stats = vector_query.search(vector, top_k=top_k,
                                                     allowed_ids=[r[0] for r in rows])
        return ids, scores, dict(vector=stats, text_filter_ids=len(rows))

    def stats(self):
        with self._lease() as c:
            self._check_ordered_schema(c)
            from . import _text_bmw
            generation = int(c.execute("SELECT value FROM config WHERE key='generation'").fetchone()[0])
            projection = _text_bmw.state(c)
            valid = bool(projection and projection.get('format') in _text_bmw.READ_FORMATS and projection['generation'] == generation)
            # COUNT(*) on the content table walks every text-bearing B-tree
            # page. Use the atomically maintained count, or the small FTS5
            # docsize table (one entry even for empty text) before BMW exists.
            count = projection['documents'] if valid else c.execute("SELECT count(*) FROM postings_docsize").fetchone()[0]
        return dict(documents=count, generation=generation, readers=self.readers,
                    sqlite_version=sqlite3.sqlite_version, cache_bytes=self.cache_bytes,
                    reader_statement_cache_entries=16, writer_statement_cache_entries=64,
                    cache_per_connection_kib=self.cache_per_connection_kib,
                    batch_bytes=self.batch_bytes, max_document_bytes=self.max_document_bytes,
                    mmap_bytes=0, temporary_storage="file", positions=True,
                    ordered_fields=dict(self.ordered_fields),
                    native_block_max_wand=self.native_library is not None,
                    block_max_wand=valid,
                    block_max_projection=projection,
                    disk_bytes=sum(p.stat().st_size for p in
                                   (self.path, Path(str(self.path)+'-wal'), Path(str(self.path)+'-shm')) if p.exists()))

    def checkpoint(self):
        """Bounded passive WAL checkpoint; concurrent readers may retain WAL pages."""
        with self._lease(True) as c:
            return tuple(c.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone())

    def close(self):
        with self._condition:
            if self._closed:
                return
            self._closed = True
            while self._active:
                self._condition.wait()
        for conn in self._connections:
            conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
