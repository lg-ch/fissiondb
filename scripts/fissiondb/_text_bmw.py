"""Incrementally maintained Block-Max WAND over disk-backed posting blocks.

Raw TF/length extrema survive changes to global N/avgdl/df. Query-time bounds
use current snapshot statistics; updates patch only affected blocks atomically
with canonical text and metadata. No corpus-sized Python index is retained.
"""
from bisect import bisect_left
from collections import OrderedDict
import heapq
import ctypes
from collections import Counter
import platform
import random
import json
import math
import re
import time

FORMAT = 4
READ_FORMATS = (3, 4)
END = 2**32


class ProjectionUnavailable(RuntimeError):
    """A projection cannot be used by this runtime; automatic mode uses FTS5."""


_fma = getattr(math, 'fma', None)
if _fma is None:
    try:
        _libm = ctypes.CDLL(None)
        _fma = _libm.fma
        _fma.argtypes = [ctypes.c_double] * 3
        _fma.restype = ctypes.c_double
    except (AttributeError, OSError):
        _fma = None
_PROFILE = None


def impact(tf, dl, avgdl, denominator_fma=False):
    norm = 1.0 - 0.75 + 0.75 * dl / avgdl
    denominator = _fma(1.2, norm, tf) if denominator_fma else tf + 1.2 * norm
    return (tf * (1.2 + 1.0)) / denominator


def _accumulate(idf, value, score, fused):
    return _fma(idf, value, score) if fused else score + idf * value


def _profile(c):
    """Match the installed SQLite build's rounding, including optional ARM FMA.

    A bounded, deterministic temporary corpus discriminates denominator and
    accumulation variants. An unrecognized arithmetic implementation fails
    explicitly instead of claiming bit-identical ranks. No main DB is changed.
    """
    global _PROFILE
    if _fma is None:
        raise ProjectionUnavailable('fused_arithmetic_unavailable')
    if _PROFILE is not None:
        return _PROFILE
    c.execute('CREATE VIRTUAL TABLE IF NOT EXISTS temp.fission_bmw_probe USING fts5(body)')
    c.execute('DELETE FROM temp.fission_bmw_probe')
    rng = random.Random(7823)
    docs = [rng.choices(['one','two','three','four','five'], k=1+(i*17)%61) +
            (['rare']*(1+i%4) if i < 19 else []) for i in range(96)]
    c.executemany('INSERT INTO temp.fission_bmw_probe(rowid,body) VALUES (?,?)',
                  ((i,' '.join(words)) for i,words in enumerate(docs)))
    counts = [Counter(words) for words in docs]
    avgdl = sum(map(len, docs)) / len(docs)
    profiles = [(False,False),(False,True),(True,False),(True,True)]
    for terms in [('one','two','three'),('rare','two','four'),('five','one'),('rare',)]:
        idfs = {}
        for term in terms:
            df = sum(term in row for row in counts)
            idf = math.log((len(docs)-df+.5)/(df+.5))
            idfs[term] = idf if idf > 0 else 1e-6
        expression = ' OR '.join('"'+term+'"' for term in terms)
        for doc, target in c.execute('SELECT rowid,-bm25(fission_bmw_probe) FROM temp.fission_bmw_probe WHERE fission_bmw_probe MATCH ?', (expression,)):
            matching = []
            for denominator_fma, accumulator_fma in profiles:
                score = 0.0
                for term in terms:
                    if counts[doc][term]:
                        score = _accumulate(idfs[term], impact(counts[doc][term],len(docs[doc]),avgdl,denominator_fma), score, accumulator_fma)
                if score == target:
                    matching.append((denominator_fma, accumulator_fma))
            profiles = matching
    c.execute('DELETE FROM temp.fission_bmw_probe')
    if not profiles:
        raise ProjectionUnavailable('sqlite_arithmetic_unsupported')
    _PROFILE = dict(denominator_fma=profiles[0][0], accumulator_fma=profiles[0][1],
                    machine=platform.machine(), sqlite_source_id=c.execute('SELECT sqlite_source_id()').fetchone()[0])
    return _PROFILE


def _sqlite_varint(data):
    value = 0
    for n, byte in enumerate(data):
        if n == 8:
            return (value << 8) | byte
        value = (value << 7) | (byte & 127)
        if byte < 128:
            return value
    raise ValueError('Invalid FTS5 document length')


def _put_varint(out, value):
    while value >= 128:
        out.append((value & 127) | 128)
        value >>= 7
    out.append(value)


def _pack(rows):
    out = bytearray()
    previous = 0
    for doc, tf, dl in rows:
        _put_varint(out, doc - previous)
        _put_varint(out, tf)
        _put_varint(out, dl)
        previous = doc
    return bytes(out)


def _unpack(data, count):
    values = []
    value = shift = 0
    for byte in data:
        value |= (byte & 127) << shift
        if byte < 128:
            values.append(value)
            value = shift = 0
        else:
            shift += 7
            if shift > 63:
                raise ValueError('Corrupt BMW varint')
    if shift or len(values) != count * 3:
        raise ValueError('Corrupt BMW posting block')
    docs, tfs, lengths = [], [], []
    doc = 0
    for i in range(0, len(values), 3):
        doc += values[i]
        if doc >= END - 1 or (docs and doc <= docs[-1]) or not 1 <= values[i+1] <= values[i+2]:
            raise ValueError('Invalid BMW posting')
        docs.append(doc)
        tfs.append(values[i+1])
        lengths.append(values[i+2])
    return docs, tfs, lengths


def state(c):
    row = c.execute("SELECT value FROM config WHERE key='block_max_wand'").fetchone()
    return json.loads(row[0]) if row else None


def _extrema(rows):
    return (max(tf for _, tf, _ in rows), min(tf for _, tf, _ in rows),
            min(dl for _, _, dl in rows), max(dl for _, _, dl in rows))


def _upper(max_tf, min_tf, min_dl, max_dl, avgdl, arithmetic):
    value = impact(max_tf, min_dl, avgdl, arithmetic["denominator_fma"])
    if max_tf == min_tf and min_dl == max_dl:
        # Every posting has the same operands: retain exact ties/early exit.
        return value
    # TF maxima and DL minima may belong to different documents. The real BM25
    # impact is monotone in these operands. Allow for the bounded rounding of
    # its positive binary64 operations (no cancellation/subnormal operands for
    # supported document lengths), rather than risk under-pruning a near tie.
    for _ in range(16):
        value = math.nextafter(value, math.inf)
    return value


def _save(c, snapshot):
    c.execute("INSERT INTO config VALUES ('block_max_wand',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
              (json.dumps(snapshot),))


def _insert_block(c, term, rows, block_id=None):
    payload = _pack(rows)
    if block_id is None:
        block_id = c.execute('INSERT INTO bmw_data(payload) VALUES (?)', (payload,)).lastrowid
    else:
        c.execute('INSERT INTO bmw_data(id,payload) VALUES (?,?)', (block_id, payload))
    c.execute('INSERT INTO bmw_headers VALUES (?,?,?,?,?,?,?,?,?)',
              (term, rows[-1][0], rows[0][0], *_extrema(rows), block_id, len(rows)))
    return len(payload)


def _create_tails(c):
    c.execute('CREATE TABLE bmw_tails (term TEXT PRIMARY KEY, last_id INTEGER NOT NULL, first_id INTEGER NOT NULL, max_tf INTEGER NOT NULL, min_tf INTEGER NOT NULL, min_dl INTEGER NOT NULL, max_dl INTEGER NOT NULL, count INTEGER NOT NULL, payload BLOB NOT NULL) WITHOUT ROWID')


def _store_tail(c, term, first, last, extrema, count, payload):
    # Cluster mutable tail payloads together, rather than rewriting scattered
    # pages of the much larger sealed-block table on every transaction.
    c.execute('INSERT INTO bmw_tails VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(term) DO UPDATE SET last_id=excluded.last_id,first_id=excluded.first_id,max_tf=excluded.max_tf,min_tf=excluded.min_tf,min_dl=excluded.min_dl,max_dl=excluded.max_dl,count=excluded.count,payload=excluded.payload',
              (term, last, first, *extrema, count, payload))


def _insert_tail(c, term, rows):
    payload = _pack(rows)
    _store_tail(c, term, rows[0][0], rows[-1][0], _extrema(rows), len(rows), payload)
    return len(payload)


def _seal_payload(c, term, first, last, extrema, count, payload):
    block_id = c.execute('INSERT INTO bmw_data(payload) VALUES (?)', (payload,)).lastrowid
    c.execute('INSERT INTO bmw_headers VALUES (?,?,?,?,?,?,?,?,?)',
              (term, last, first, *extrema, block_id, count))


def _upgrade_tails(c, snapshot):
    """One-time format-3 migration; move only each term's last partial block."""
    if snapshot['format'] == FORMAT:
        return snapshot
    if snapshot['format'] != 3:
        raise ProjectionUnavailable('initial_block_max_build_required')
    began = time.perf_counter()
    c.execute('DROP TABLE IF EXISTS bmw_tails')
    _create_tails(c)
    moved = 0
    for (term,) in c.execute('SELECT term FROM bmw_terms'):
        header = c.execute('SELECT last_id,first_id,max_tf,min_tf,min_dl,max_dl,block_id,count FROM bmw_headers WHERE term=? ORDER BY last_id DESC LIMIT 1', (term,)).fetchone()
        if header and header[7] < snapshot['block_size']:
            payload = c.execute('SELECT payload FROM bmw_data WHERE id=?', (header[6],)).fetchone()[0]
            _store_tail(c, term, header[1], header[0], header[2:6], header[7], payload)
            c.execute('DELETE FROM bmw_headers WHERE term=? AND last_id=?', (term, header[0]))
            c.execute('DELETE FROM bmw_data WHERE id=?', (header[6],))
            moved += 1
    snapshot['format'] = FORMAT
    snapshot['tail_migration'] = dict(blocks_moved=moved, seconds=time.perf_counter()-began)
    _save(c, snapshot)
    return snapshot


def upgrade(c):
    """Explicit migration before a latency-sensitive ingestion session."""
    c.execute('BEGIN IMMEDIATE')
    try:
        snapshot = state(c)
        generation = int(c.execute("SELECT value FROM config WHERE key='generation'").fetchone()[0])
        if not snapshot or snapshot['generation'] != generation or snapshot.get('format') not in READ_FORMATS:
            raise ProjectionUnavailable('initial_block_max_build_required')
        result = _upgrade_tails(c, snapshot)
        c.execute('COMMIT')
        return result
    except BaseException:
        if c.in_transaction:
            c.execute('ROLLBACK')
        raise


def rebuild(c, generation, block_size, progress=None):
    """One initial build/migration; later mutations maintain the projection."""
    started = time.perf_counter()
    c.execute('BEGIN IMMEDIATE')
    try:
        arithmetic = _profile(c)
        generation = int(c.execute("SELECT value FROM config WHERE key='generation'").fetchone()[0])
        # DDL and data publication share the transaction; old WAL readers keep
        # their schema/data snapshot, including when upgrading format 2.
        for table in ('bmw_terms', 'bmw_headers', 'bmw_data', 'bmw_tails'):
            c.execute('DROP TABLE IF EXISTS ' + table)
        c.execute('CREATE TABLE bmw_terms (term TEXT PRIMARY KEY, df INTEGER NOT NULL, max_tf INTEGER NOT NULL, min_tf INTEGER NOT NULL, min_dl INTEGER NOT NULL, max_dl INTEGER NOT NULL) WITHOUT ROWID')
        c.execute('CREATE TABLE bmw_headers (term TEXT NOT NULL, last_id INTEGER NOT NULL, first_id INTEGER NOT NULL, max_tf INTEGER NOT NULL, min_tf INTEGER NOT NULL, min_dl INTEGER NOT NULL, max_dl INTEGER NOT NULL, block_id INTEGER NOT NULL, count INTEGER NOT NULL, PRIMARY KEY(term,last_id)) WITHOUT ROWID')
        c.execute('CREATE TABLE bmw_data (id INTEGER PRIMARY KEY, payload BLOB NOT NULL)')
        _create_tails(c)
        c.execute('CREATE VIRTUAL TABLE IF NOT EXISTS temp.fission_bmw_terms USING fts5vocab(main,postings,row)')
        c.execute('CREATE VIRTUAL TABLE IF NOT EXISTS temp.fission_bmw_instances USING fts5vocab(main,postings,instance)')
        count = tokens = 0
        for (size,) in c.execute('SELECT sz FROM postings_docsize'):
            count += 1
            tokens += _sqlite_varint(size)
        terms = blocks = postings = payload_bytes = 0
        last_report = started
        for term, df in c.execute('SELECT term,doc FROM temp.fission_bmw_terms'):
            rows = []
            extrema = [0, END, END, 0]
            seen = 0
            def flush():
                nonlocal blocks, payload_bytes
                values = _extrema(rows)
                extrema[:] = [max(extrema[0], values[0]), min(extrema[1], values[1]),
                              min(extrema[2], values[2]), max(extrema[3], values[3])]
                payload_bytes += (_insert_block if len(rows) == block_size else _insert_tail)(c, term, rows)
                blocks += 1
                rows.clear()
            sql = ('SELECT v.doc,count(*),s.sz FROM temp.fission_bmw_instances AS v '
                   'JOIN postings_docsize AS s ON s.id=v.doc WHERE v.term=? GROUP BY v.doc')
            for doc, tf, size in c.execute(sql, (term,)):
                rows.append((doc, tf, _sqlite_varint(size)))
                seen += 1
                if len(rows) == block_size:
                    flush()
            if rows:
                flush()
            if seen != df:
                raise ValueError('FTS5 document frequency changed within snapshot')
            c.execute('INSERT INTO bmw_terms VALUES (?,?,?,?,?,?)', (term, df, *extrema))
            terms += 1
            postings += seen
            if progress and time.perf_counter() - last_report >= 5:
                progress(dict(terms=terms, postings=postings, blocks=blocks,
                              seconds=time.perf_counter()-started))
                last_report = time.perf_counter()
        result = dict(format=FORMAT, arithmetic=arithmetic, generation=generation,
                      documents=count, tokens=tokens, avgdl=tokens/count if count else 0.0,
                      block_size=block_size, terms=terms, blocks=blocks, postings=postings,
                      payload_bytes=payload_bytes, live_transactions=0,
                      build_seconds=time.perf_counter()-started)
        _save(c, result)
        c.execute('COMMIT')
        return result
    except BaseException:
        if c.in_transaction:
            c.execute('ROLLBACK')
        raise


def begin_update(c):
    """Called inside the writer transaction; bounded on-disk staging per batch."""
    snapshot = state(c)
    generation = int(c.execute("SELECT value FROM config WHERE key='generation'").fetchone()[0])
    if not snapshot or snapshot.get('format') not in READ_FORMATS or snapshot['generation'] != generation:
        return None
    snapshot = _upgrade_tails(c, snapshot)
    c.execute('CREATE TEMP TABLE IF NOT EXISTS fission_bmw_changes (term TEXT NOT NULL, doc INTEGER NOT NULL, tf INTEGER NOT NULL, dl INTEGER NOT NULL, df_delta INTEGER NOT NULL, PRIMARY KEY(term,doc)) WITHOUT ROWID')
    c.execute('DELETE FROM temp.fission_bmw_changes')
    c.execute("CREATE VIRTUAL TABLE IF NOT EXISTS temp.fission_bmw_update USING fts5(body, tokenize='unicode61 remove_diacritics 2')")
    c.execute('CREATE VIRTUAL TABLE IF NOT EXISTS temp.fission_bmw_update_terms USING fts5vocab(temp,fission_bmw_update,instance)')
    return snapshot


def stage_update(c, snapshot, doc, new_text):
    """Tokenize only old/new text; stage a net change even for repeated IDs."""
    if snapshot is None:
        return
    old = c.execute('SELECT body FROM documents WHERE id=?', (doc,)).fetchone()
    # Metadata-only changes need no posting edits, but still publish generation.
    if old is not None and old[0] == new_text:
        return
    c.execute('DELETE FROM temp.fission_bmw_update')
    if old is not None:
        c.execute('INSERT INTO temp.fission_bmw_update(rowid,body) VALUES (0,?)', old)
    if new_text is not None:
        c.execute('INSERT INTO temp.fission_bmw_update(rowid,body) VALUES (1,?)', (new_text,))
    lengths = dict((i, _sqlite_varint(sz)) for i, sz in c.execute('SELECT id,sz FROM temp.fission_bmw_update_docsize'))
    old_dl, new_dl = lengths.get(0, 0), lengths.get(1, 0)
    snapshot['documents'] += int(new_text is not None) - int(old is not None)
    snapshot['tokens'] += new_dl - old_dl
    rows = c.execute('SELECT term,sum(doc=0),sum(doc=1) FROM temp.fission_bmw_update_terms GROUP BY term')
    c.executemany('INSERT INTO temp.fission_bmw_changes VALUES (?,?,?,?,?) '
                  'ON CONFLICT(term,doc) DO UPDATE SET tf=excluded.tf,dl=excluded.dl,df_delta=df_delta+excluded.df_delta',
                  ((term, doc, new_tf, new_dl, int(new_tf > 0)-int(old_tf > 0))
                   for term, old_tf, new_tf in rows))


def _changed_block(c, term, doc):
    tail = c.execute('SELECT last_id,first_id,max_tf,min_tf,min_dl,max_dl,NULL,count,payload FROM bmw_tails WHERE term=?', (term,)).fetchone()
    if tail and doc >= tail[1]:
        return tail, True, tail[0] if doc <= tail[0] else END
    header = c.execute('SELECT last_id,first_id,max_tf,min_tf,min_dl,max_dl,block_id,count FROM bmw_headers WHERE term=? AND last_id>=? ORDER BY last_id LIMIT 1', (term, doc)).fetchone()
    if header:
        payload = c.execute('SELECT payload FROM bmw_data WHERE id=?', (header[6],)).fetchone()[0]
        return (*header, payload), False, header[0]
    return tail, True, tail[0] if tail and doc <= tail[0] else END


def _append_tail(c, term, header, additions, snapshot, counters):
    """Append deltas to a compressed tail; never decode/re-encode old postings."""
    if header:
        payload = bytearray(header[8])
        first, last, extrema, count = header[1], header[0], header[2:6], header[7]
        snapshot['blocks'] -= 1
        snapshot['payload_bytes'] -= len(payload)
        c.execute('DELETE FROM bmw_tails WHERE term=?', (term,))
    else:
        payload = bytearray()
        first = last = count = 0
        extrema = None
    for doc, tf, dl in additions:
        if count == 0:
            first = doc
            last = 0
            extrema = (tf, tf, dl, dl)
        else:
            extrema = (max(extrema[0], tf), min(extrema[1], tf),
                       min(extrema[2], dl), max(extrema[3], dl))
        _put_varint(payload, doc-last)
        _put_varint(payload, tf)
        _put_varint(payload, dl)
        last = doc
        count += 1
        if count == snapshot['block_size']:
            _seal_payload(c, term, first, last, extrema, count, bytes(payload))
            snapshot['blocks'] += 1
            snapshot['payload_bytes'] += len(payload)
            counters['blocks_written'] += 1
            counters['blocks_sealed'] += 1
            payload = bytearray()
            count = 0
    if count:
        _store_tail(c, term, first, last, extrema, count, bytes(payload))
        snapshot['blocks'] += 1
        snapshot['payload_bytes'] += len(payload)
        counters['blocks_written'] += 1
        counters['tails_written'] += 1


def finish_update(c, snapshot):
    """Update compact tails; replace sealed blocks only for edits/deletes."""
    if snapshot is None:
        return
    started = time.perf_counter()
    counters = dict(changed_terms=0, blocks_read=0, blocks_written=0,
                    tails_written=0, blocks_sealed=0, sealed_blocks_rewritten=0,
                    posting_rows_decoded=0)
    for term, df_delta in c.execute('SELECT term,sum(df_delta) FROM temp.fission_bmw_changes GROUP BY term'):
        previous = c.execute('SELECT df,max_tf,min_tf,min_dl,max_dl FROM bmw_terms WHERE term=?', (term,)).fetchone()
        new_df = (previous[0] if previous else 0) + df_delta
        counters['changed_terms'] += 1
        changes = iter(c.execute('SELECT doc,tf,dl FROM temp.fission_bmw_changes WHERE term=? ORDER BY doc', (term,)))
        pending = next(changes, None)
        while pending is not None:
            header, tail, end = _changed_block(c, term, pending[0])
            updates = []
            while pending is not None and pending[0] <= end:
                updates.append(pending)
                pending = next(changes, None)
            if header:
                counters['blocks_read'] += 1
            if tail and (header is None or updates[0][0] > header[0]):
                # Deleting an ID absent at transaction start may leave a net
                # zero staged change. It has no posting to remove here.
                additions = [row for row in updates if row[1]]
                if additions:
                    _append_tail(c, term, header, additions, snapshot, counters)
                continue
            contents = {}
            reuse = None
            if header:
                payload = header[8]
                ids, tfs, lengths = _unpack(payload, header[7])
                counters['posting_rows_decoded'] += len(ids)
                contents = dict(zip(ids, zip(tfs, lengths)))
                if tail:
                    c.execute('DELETE FROM bmw_tails WHERE term=?', (term,))
                else:
                    reuse = header[6]
                    c.execute('DELETE FROM bmw_headers WHERE term=? AND last_id=?', (term, header[0]))
                    c.execute('DELETE FROM bmw_data WHERE id=?', (reuse,))
                    counters['sealed_blocks_rewritten'] += 1
                snapshot['blocks'] -= 1
                snapshot['payload_bytes'] -= len(payload)
            for doc, tf, dl in updates:
                if tf:
                    contents[doc] = (tf, dl)
                else:
                    contents.pop(doc, None)
            rows = [(doc, *values) for doc, values in sorted(contents.items())]
            for offset in range(0, len(rows), snapshot['block_size']):
                block = rows[offset:offset+snapshot['block_size']]
                if tail and len(block) < snapshot['block_size']:
                    size = _insert_tail(c, term, block)
                    counters['tails_written'] += 1
                else:
                    size = _insert_block(c, term, block, reuse if offset == 0 else None)
                    counters['blocks_sealed'] += int(tail)
                snapshot['payload_bytes'] += size
                snapshot['blocks'] += 1
                counters['blocks_written'] += 1
        if new_df < 0:
            raise ValueError('Negative BMW document frequency')
        if new_df == 0:
            c.execute('DELETE FROM bmw_terms WHERE term=?', (term,))
            snapshot['terms'] -= int(previous is not None)
        else:
            fresh = c.execute('SELECT max(tf),min(tf),min(dl),max(dl) FROM temp.fission_bmw_changes WHERE term=? AND tf>0', (term,)).fetchone()
            extrema = previous[1:] if previous else fresh
            if previous and fresh[0] is not None:
                extrema = (max(extrema[0],fresh[0]), min(extrema[1],fresh[1]),
                           min(extrema[2],fresh[2]), max(extrema[3],fresh[3]))
            c.execute('INSERT INTO bmw_terms VALUES (?,?,?,?,?,?) ON CONFLICT(term) DO UPDATE SET df=excluded.df,max_tf=excluded.max_tf,min_tf=excluded.min_tf,min_dl=excluded.min_dl,max_dl=excluded.max_dl',
                      (term, new_df, *extrema))
            snapshot['terms'] += int(previous is None)
        snapshot['postings'] += df_delta
    snapshot['avgdl'] = snapshot['tokens']/snapshot['documents'] if snapshot['documents'] else 0.0
    snapshot['generation'] += 1
    snapshot['live_transactions'] += 1
    snapshot['last_update'] = dict(**counters, seconds=time.perf_counter()-started)
    _save(c, snapshot)
    c.execute('DELETE FROM temp.fission_bmw_changes')
    c.execute('DELETE FROM temp.fission_bmw_update')


def _normalize(c, expression):
    words = re.findall(r'"([^\"]*)"', expression)
    if not words:
        return []
    c.execute("CREATE VIRTUAL TABLE IF NOT EXISTS temp.fission_bmw_query USING fts5(body, tokenize='unicode61 remove_diacritics 2')")
    c.execute('CREATE VIRTUAL TABLE IF NOT EXISTS temp.fission_bmw_query_terms USING fts5vocab(temp,fission_bmw_query,instance)')
    c.execute('DELETE FROM temp.fission_bmw_query')
    c.executemany('INSERT INTO temp.fission_bmw_query(rowid,body) VALUES (?,?)', enumerate(words, 1))
    rows = c.execute('SELECT doc,term,offset FROM temp.fission_bmw_query_terms ORDER BY doc,offset').fetchall()
    # A Python word that SQLite tokenizes into a phrase needs positional search.
    if len(rows) != len(words) or any(doc != i or offset != 0 for i, (doc, _, offset) in enumerate(rows, 1)):
        return None
    return [term for _, term, _ in rows]


class _Iterator:
    def __init__(self, c, term, idf, upper, avgdl, stats, arithmetic, tails):
        self.c, self.term, self.idf, self.upper = c, term, idf, upper
        self.avgdl, self.stats, self.arithmetic = avgdl, stats, arithmetic
        self.tails = tails
        self.tail_payload = None
        self.doc = END
        self.header = None
        self.docs = self.tfs = self.lengths = None
        self.pos = 0
        self._header(0)

    def _header(self, target):
        self.stats['header_seeks'] += 1
        self.header = self.c.execute(
            'SELECT last_id,first_id,max_tf,min_tf,min_dl,max_dl,block_id,count FROM bmw_headers '
            'WHERE term=? AND last_id>=? ORDER BY last_id LIMIT 1', (self.term, target)).fetchone()
        self.tail_payload = None
        if self.header is None and self.tails:
            row = self.c.execute('SELECT last_id,first_id,max_tf,min_tf,min_dl,max_dl,NULL,count,payload FROM bmw_tails WHERE term=? AND last_id>=?', (self.term, target)).fetchone()
            if row:
                self.header = row[:8]
                self.tail_payload = row[8]
        self.docs = self.tfs = self.lengths = None
        self.pos = 0
        self.doc = self.header[1] if self.header else END
        self.block_upper = _upper(*self.header[2:6], self.avgdl, self.arithmetic) if self.header else 0.0
        if self.header and target > self.doc:
            self._load()
            self.pos = bisect_left(self.docs, target)
            self.doc = self.docs[self.pos]

    def _load(self):
        if self.docs is not None:
            return
        row = (self.tail_payload,) if self.tail_payload is not None else self.c.execute('SELECT payload FROM bmw_data WHERE id=?', (self.header[6],)).fetchone()
        if row is None:
            raise ValueError('Missing BMW payload')
        self.stats['blocks_decoded'] += 1
        self.stats['posting_bytes'] += len(row[0])
        self.docs, self.tfs, self.lengths = _unpack(row[0], self.header[7])
        if self.docs[0] != self.header[1] or self.docs[-1] != self.header[0]:
            raise ValueError('BMW block/header mismatch')

    def seek(self, target):
        if self.doc >= target:
            return
        if target > self.header[0]:
            self._header(target)
        else:
            self._load()
            self.pos = bisect_left(self.docs, target, self.pos)
            self.doc = self.docs[self.pos]

    def score(self):
        self._load()
        return impact(self.tfs[self.pos], self.lengths[self.pos], self.avgdl, self.arithmetic["denominator_fma"])

    def advance(self):
        self._load()
        self.pos += 1
        if self.pos == len(self.docs):
            self._header(self.header[0] + 1)
        else:
            self.doc = self.docs[self.pos]


def prefer_fts5(c, expression, mode):
    """Avoid BMW setup for <=512 postings; exact cheap normalization for ASCII.

    This is a cost heuristic, not a quality cutoff. Non-ASCII queries retain the
    canonical SQLite tokenizer. Users can force either backend for comparisons.
    """
    words = re.findall(r'"([^\"]*)"', expression)
    if not words or any(not re.fullmatch('[A-Za-z0-9]+', w) for w in words):
        return False
    words = list(dict.fromkeys(w.lower() for w in words))
    rows = dict(c.execute('SELECT term,df FROM bmw_terms WHERE term IN (' + ','.join('?' for _ in words) + ')', words))
    upper = min(rows.get(w, 0) for w in words) if mode == 'all' else sum(rows.values())
    return upper <= 512


class _Filter:
    """Bounded LRU of 1024 IDs, loaded from actual posting blocks, not ID ranges."""
    def __init__(self, c, suffix, params, stats):
        self.c, self.params, self.stats = c, params, stats
        self.suffix = suffix.replace('postings.rowid', 'd.id')
        # Use a fixed SQL shape for all posting tails. Variable IN-list lengths
        # multiplied large metadata predicates into 128 cached VM programs per
        # connection. Candidate IDs already come from the live posting snapshot;
        # testing metadata needs no read of the text-bearing documents table.
        self.sql = ('WITH d(id) AS (VALUES ' + ','.join('(?)' for _ in range(128)) +
                    ') SELECT d.id FROM d WHERE 1' + self.suffix)
        self.cache = OrderedDict()

    def contains(self, doc, hint):
        if doc not in self.cache:
            hint._load()
            ids = [i for i in hint.docs[hint.pos:hint.pos+128] if i not in self.cache]
            self.stats['filter_blocks'] += 1
            # Repeating a real ID preserves membership semantics; cache only
            # the actual candidate set, never fabricated/sentinel document IDs.
            bound_ids = ids + [ids[-1]] * (128-len(ids))
            allowed = {r[0] for r in self.c.execute(self.sql, [*bound_ids, *self.params])}
            for candidate in ids:
                self.cache[candidate] = candidate in allowed
                if len(self.cache) > 1024:
                    self.cache.popitem(last=False)
        self.cache.move_to_end(doc)
        return self.cache[doc]


def search(c, expression, mode, top_k, suffix, params, snapshot):
    arithmetic = _profile(c)
    if arithmetic != snapshot['arithmetic']:
        raise ProjectionUnavailable('projection_arithmetic_mismatch')
    phrases = _normalize(c, expression)
    if phrases is None:
        return None
    stats = dict(blocks_decoded=0, posting_bytes=0, header_seeks=0, candidates_scored=0,
                 blocks_pruned=0, wand_seeks=0, global_terminations=0, filter_blocks=0)
    if not phrases:
        return [], [], stats
    cursors = {}
    for term in dict.fromkeys(phrases):
        row = c.execute('SELECT df,max_tf,min_tf,min_dl,max_dl FROM bmw_terms WHERE term=?', (term,)).fetchone()
        if row:
            idf = math.log((snapshot['documents'] - row[0] + .5) / (row[0] + .5))
            if idf <= 0:
                idf = 1e-6
            upper = _upper(*row[1:], snapshot['avgdl'], arithmetic)
            cursors[term] = _Iterator(c, term, idf, upper, snapshot['avgdl'], stats, arithmetic, snapshot['format'] >= 4)
        elif mode == 'all':
            return [], [], stats
    heap = []  # root is worst: lowest score, then largest ID
    allow = _Filter(c, suffix, params, stats) if suffix else None

    def competitive(upper, first_doc):
        return len(heap) < top_k or (upper, -first_doc) > heap[0]

    def bound(active, block=False):
        # Match phrase accumulation order, including repeated normalized words.
        value = 0.0
        for term in phrases:
            if term in active:
                it = active[term]
                value = _accumulate(it.idf, it.block_upper if block else it.upper, value, arithmetic["accumulator_fma"])
        return value

    while True:
        active = {t: it for t, it in cursors.items() if it.doc < END}
        if not active or (mode == 'all' and len(active) != len(cursors)):
            break
        ordered = sorted(active.values(), key=lambda it: it.doc)
        first = ordered[0].doc
        if not competitive(bound(active), first):
            stats['global_terminations'] += 1
            break
        # Every current block bound is valid through the earliest block end.
        end = min(it.header[0] for it in ordered)
        if not competitive(bound(active, True), first):
            for it in ordered:
                if it.doc <= end:
                    stats['blocks_pruned'] += 1
                    it.seek(end + 1)
            continue
        if mode == 'all':
            pivot = ordered[-1].doc
        else:
            prefix = {}
            pivot = None
            for it in ordered:
                prefix[it.term] = it
                if competitive(bound(prefix), it.doc):
                    pivot = it.doc
                    break
            if pivot is None:
                stats['global_terminations'] += 1
                break
        if first != pivot:
            for it in ordered:
                if it.doc < pivot:
                    stats['wand_seeks'] += 1
                    it.seek(pivot)
            continue
        matched = {t: it for t, it in active.items() if it.doc == pivot}
        if allow is None or allow.contains(pivot, next(iter(matched.values()))):
            stats['candidates_scored'] += 1
            contributions = {t: it.score() for t, it in matched.items()}
            score = 0.0
            for term in phrases:
                if term in contributions:
                    score = _accumulate(active[term].idf, contributions[term], score, arithmetic["accumulator_fma"])
            hit = score, -pivot
            if len(heap) < top_k:
                heapq.heappush(heap, hit)
            elif hit > heap[0]:
                heapq.heapreplace(heap, hit)
        for it in matched.values():
            it.advance()
    ranked = sorted(heap, reverse=True)
    return [-doc for _, doc in ranked], [score for score, _ in ranked], stats
