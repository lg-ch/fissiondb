"""Explicitly loaded SQLite-native BMW over the caller's existing snapshot.

There is no compile-on-query path and no CPython connection-pointer access.
The SQLite extension owns bounded per-query cursors, a heap and eligibility
sets (at most 32 MiB per active filtered query), with an exact filter-LRU fallback.
"""
from pathlib import Path
import math
import operator
import sqlite3
import struct

from . import _text_bmw as reference

REQUEST_MAGIC = 0x314E4D42
GLOBAL_REQUEST_MAGIC = 0x324E4D42
OUTPUT_MAGIC = 0x314F4D42
FILTER_OUTPUT_MAGIC = 0x324F4D42
MAX_INPUT = 2 * 1024 * 1024
STAT_NAMES = ('blocks_decoded', 'posting_bytes', 'header_seeks', 'candidates_scored',
              'blocks_pruned', 'wand_seeks', 'global_terminations', 'filter_blocks')
FILTER_STAT_NAMES = STAT_NAMES + ('filter_prepare_rows', 'filter_prepare_bytes',
                                 'filter_mode', 'filter_prepare_us', 'filter_checks')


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
            # Loading an older library after a newer one must not inherit the
            # previous library's optional capability on this connection.
            connection.create_function('fission_bmw_filter_version', 0, lambda: 0)
            connection.create_function('fission_bmw_global_version', 0, lambda: 0)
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


def _global_statistics(phrases, snapshot, statistics):
    """Validate explicit corpus statistics; the coordinator pins their snapshots."""
    if not isinstance(statistics, dict) or set(statistics) != {'documents', 'tokens', 'dfs'}:
        raise ValueError('Global BMW statistics require documents, tokens and dfs')
    documents = _integer(statistics['documents'], snapshot['documents'], (1 << 63)-1,
                         'global documents')
    tokens = _integer(statistics['tokens'], snapshot['tokens'], (1 << 63)-1,
                      'global tokens')
    dfs = statistics['dfs']
    if (not isinstance(dfs, dict) or set(dfs) != set(phrases) or
            (not documents and tokens)):
        raise ValueError('Global BMW statistics must cover every normalized query term')
    dfs = {term: _integer(df, 0, documents if tokens else 0, 'global DF')
           for term, df in dfs.items()}
    return documents, tokens, dfs


def _request(phrases, mode, top_k, snapshot, arithmetic, global_statistics=None):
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
    global_values = (_global_statistics(phrases, snapshot, global_statistics)
                     if global_statistics is not None else None)
    magic = GLOBAL_REQUEST_MAGIC if global_values is not None else REQUEST_MAGIC
    result = bytearray(struct.pack('<8IdQ', magic, mode == 'all', top_k,
        len(phrases), version, bool(arithmetic['denominator_fma']),
        bool(arithmetic['accumulator_fma']), block_size, avgdl, documents))
    if global_values is not None:
        result += struct.pack('<QQ', *global_values[:2])
    for phrase in phrases:
        raw = phrase.encode('utf-8')
        if not raw or len(raw) > 16384 or b'\0' in raw:
            raise ValueError('Invalid native BMW normalized term')
        result += struct.pack('<I', len(raw))
        if global_values is not None:
            result += struct.pack('<Q', global_values[2][phrase])
        result += raw
    if len(result) > MAX_INPUT:
        raise ValueError('Native BMW request too large')
    return bytes(result)


def _filter_plan(streams):
    """Bounded native plan; SQL comes only from TextIndex's metadata compiler."""
    if not isinstance(streams, (list, tuple)) or not 1 <= len(streams) <= 32:
        raise ValueError('Expected 1..32 native BMW metadata streams')
    result = bytearray(struct.pack('<I', len(streams)))
    for sql in streams:
        if not isinstance(sql, str) or not sql or '\0' in sql:
            raise ValueError('Invalid native BMW metadata stream')
        raw = sql.encode('utf-8')
        if len(result) + 4 + len(raw) > 128 * 1024:
            raise ValueError('Native BMW metadata plan exceeds 128 KiB')
        result += struct.pack('<I', len(raw)) + raw
    return bytes(result)


def search(connection, expression, mode, top_k, suffix, params, snapshot, *, library=None,
           filter_streams=None, global_statistics=None):
    """Same lexical result as reference.search, using its tokenizer/arithmetic.

    The caller holds a TextIndex read lease. Optional SQL suffix/parameters are
    internally compiled metadata predicates, never user-supplied SQL. All SQL
    and native evaluation run on this same connection and transaction. Optional
    global_statistics supplies documents, tokens and normalized query-term dfs
    across pinned shards. Both IDF and pruning bounds use those statistics;
    unsupported native libraries/tokenization fail rather than use local BM25.
    """
    if not connection.in_transaction:
        raise ValueError('Native BMW requires an existing read transaction')
    if library is not None:
        install(connection, library)
    if global_statistics is not None:
        try:
            version = connection.execute('SELECT fission_bmw_global_version()').fetchone()[0]
        except sqlite3.OperationalError as error:
            if 'no such function: fission_bmw_global_version' not in str(error):
                raise
            version = 0
        if version != 1:
            raise reference.ProjectionUnavailable('native_global_statistics_unsupported')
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
        if global_statistics is not None:
            raise reference.ProjectionUnavailable('global_query_tokenization_unsupported')
        return None
    if not isinstance(suffix, str) or '\0' in suffix or len(suffix.encode('utf-8')) > 128 * 1024:
        raise ValueError('Invalid native BMW compiled filter')
    request = _request(phrases, mode, top_k, snapshot, arithmetic, global_statistics)
    arguments = (request, suffix, _parameters(params))
    use_filter_plan = False
    if suffix and filter_streams:
        # Older explicitly selected libraries keep the exact legacy path.
        try:
            version = connection.execute('SELECT fission_bmw_filter_version()').fetchone()[0]
        except sqlite3.OperationalError as error:
            if 'no such function: fission_bmw_filter_version' not in str(error):
                raise
        else:
            use_filter_plan = version == 1
    if use_filter_plan:
        blob = connection.execute('SELECT fission_bmw_search(?,?,?,?)',
                                  (*arguments, _filter_plan(filter_streams))).fetchone()[0]
    else:
        blob = connection.execute('SELECT fission_bmw_search(?,?,?)', arguments).fetchone()[0]
    if not isinstance(blob, bytes) or len(blob) < 72:
        raise RuntimeError('Invalid native BMW response')
    magic, count = struct.unpack_from('<II', blob)
    names = FILTER_STAT_NAMES if use_filter_plan else STAT_NAMES
    header_bytes = 8 + 8 * len(names)
    expected_magic = FILTER_OUTPUT_MAGIC if use_filter_plan else OUTPUT_MAGIC
    if magic != expected_magic or count > top_k or len(blob) != header_bytes + count * 12:
        raise RuntimeError('Invalid native BMW response shape')
    values = struct.unpack_from('<' + 'Q' * len(names), blob, 8)
    rows = [struct.unpack_from('<Id', blob, header_bytes+i*12) for i in range(count)]
    if any(doc >= (1 << 32)-1 or not math.isfinite(score) for doc, score in rows):
        raise RuntimeError('Invalid native BMW result value')
    return [r[0] for r in rows], [r[1] for r in rows], dict(zip(names, values))
