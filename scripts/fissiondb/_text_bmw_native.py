"""Explicitly loaded SQLite-native BMW over the caller's existing snapshot.

There is no compile-on-query path and no CPython connection-pointer access.
The SQLite extension owns only bounded per-query cursors, a heap and filter LRU.
"""
from pathlib import Path
import math
import operator
import sqlite3
import struct

from . import _text_bmw as reference

REQUEST_MAGIC = 0x314E4D42
OUTPUT_MAGIC = 0x314F4D42
MAX_INPUT = 2 * 1024 * 1024
STAT_NAMES = ('blocks_decoded', 'posting_bytes', 'header_seeks', 'candidates_scored',
              'blocks_pruned', 'wand_seeks', 'global_terminations', 'filter_blocks')


def install(connection, library):
    """Load a specified local library on this connection; keep loading disabled."""
    path = str(Path(library).resolve(strict=True))
    try:
        previous = connection.execute('SELECT fission_bmw_library_path()').fetchone()[0]
    except sqlite3.OperationalError:
        previous = None
    if previous != path:
        connection.enable_load_extension(True)
        try:
            connection.load_extension(path)
        finally:
            connection.enable_load_extension(False)
        connection.create_function('fission_bmw_library_path', 0, lambda: path)
    version = connection.execute('SELECT fission_bmw_version()').fetchone()[0]
    if version != 1:
        raise reference.ProjectionUnavailable('native_protocol_unsupported')


def _integer(value, low, high, name):
    if isinstance(value, bool):
        raise ValueError('Invalid native BMW ' + name)
    value = operator.index(value)
    if not low <= value <= high:
        raise ValueError('Invalid native BMW ' + name)
    return value


def _parameters(params):
    if len(params) > 4096:
        raise ValueError('Too many native BMW filter parameters')
    result = bytearray(struct.pack('<I', len(params)))
    for value in params:
        if value is None:
            tag, payload = 0, b''
        elif isinstance(value, str):
            tag, payload = 3, value.encode('utf-8')
        elif isinstance(value, (bytes, bytearray, memoryview)):
            tag, payload = 4, bytes(value)
        elif isinstance(value, float):
            if not math.isfinite(value):
                raise ValueError('Native BMW SQL parameters must be finite')
            tag, payload = 2, struct.pack('<d', value)
        else:
            number = operator.index(value)
            if not -(1 << 63) <= number < (1 << 63):
                raise ValueError('Native BMW SQL integer exceeds int64')
            tag, payload = 1, struct.pack('<q', number)
        if len(payload) > MAX_INPUT or len(result) + 8 + len(payload) > MAX_INPUT:
            raise ValueError('Native BMW parameters exceed the bounded request')
        result += struct.pack('<II', tag, len(payload)) + payload
    return bytes(result)


def _request(phrases, mode, top_k, snapshot, arithmetic):
    top_k = _integer(top_k, 1, 10000, 'top_k')
    if mode not in ('any', 'all') or len(phrases) > 64:
        raise ValueError('Invalid native BMW mode or phrase count')
    version = _integer(snapshot['format'], 3, 4, 'format')
    block_size = _integer(snapshot['block_size'], 16, 1024, 'block_size')
    documents = _integer(snapshot['documents'], 0, (1 << 32)-1, 'documents')
    avgdl = float(snapshot['avgdl'])
    # Documents with no tokenizer terms are valid: N>0, tokens=0, avgdl=0.
    # Native term lookup rejects any inconsistent positive DF in that state.
    if not math.isfinite(avgdl) or avgdl < 0:
        raise ValueError('Invalid native BMW mean document length')
    result = bytearray(struct.pack('<8IdQ', REQUEST_MAGIC, mode == 'all', top_k,
        len(phrases), version, bool(arithmetic['denominator_fma']),
        bool(arithmetic['accumulator_fma']), block_size, avgdl, documents))
    for phrase in phrases:
        raw = phrase.encode('utf-8')
        if not raw or len(raw) > 16384 or b'\0' in raw:
            raise ValueError('Invalid native BMW normalized term')
        result += struct.pack('<I', len(raw)) + raw
    if len(result) > MAX_INPUT:
        raise ValueError('Native BMW request too large')
    return bytes(result)


def search(connection, expression, mode, top_k, suffix, params, snapshot, *, library=None):
    """Same lexical result as reference.search, using its tokenizer/arithmetic.

    The caller holds a TextIndex read lease. Optional SQL suffix/parameters are
    internally compiled metadata predicates, never user-supplied SQL. All SQL
    and native evaluation run on this same connection and transaction.
    """
    if not connection.in_transaction:
        raise ValueError('Native BMW requires an existing read transaction')
    if library is not None:
        install(connection, library)
    arithmetic = reference._profile(connection)
    if arithmetic != snapshot['arithmetic']:
        raise reference.ProjectionUnavailable('projection_arithmetic_mismatch')
    # Explicit callers receive the same protection as TextIndex._search.
    current = reference.state(connection)
    generation = int(connection.execute("SELECT value FROM config WHERE key='generation'").fetchone()[0])
    if current != snapshot or snapshot['generation'] != generation:
        raise reference.ProjectionUnavailable('projection_missing_or_stale')
    phrases = reference._normalize(connection, expression)
    if phrases is None:
        return None
    if not isinstance(suffix, str) or '\0' in suffix or len(suffix.encode('utf-8')) > 128 * 1024:
        raise ValueError('Invalid native BMW compiled filter')
    request = _request(phrases, mode, top_k, snapshot, arithmetic)
    blob = connection.execute('SELECT fission_bmw_search(?,?,?)',
                              (request, suffix, _parameters(params))).fetchone()[0]
    if not isinstance(blob, bytes) or len(blob) < 72:
        raise RuntimeError('Invalid native BMW response')
    magic, count, *values = struct.unpack_from('<II8Q', blob)
    if magic != OUTPUT_MAGIC or count > top_k or len(blob) != 72 + count * 12:
        raise RuntimeError('Invalid native BMW response shape')
    rows = [struct.unpack_from('<Id', blob, 72+i*12) for i in range(count)]
    if any(doc >= (1 << 32)-1 or not math.isfinite(score) for doc, score in rows):
        raise RuntimeError('Invalid native BMW result value')
    return [r[0] for r in rows], [r[1] for r in rows], dict(zip(STAT_NAMES, values))
