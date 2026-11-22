#!/usr/bin/env python3
"""Exhaustive filtered dense/BM25/RRF references over a verified private corpus.

Predicate truth uses raw per-document metadata and an independent evaluator;
no native ANN cell, mask, shortlist or metadata-filter encoder is consulted.
Dense scores are dot(normalized query, stored float16 row), without normalizing
the stored row again. FTS5 retains global corpus statistics while filtering
before top100. Preparation memory is distinct from timed retrieval memory.
"""
import os
os.environ.update(OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1')
import argparse
from contextlib import ExitStack
import datetime as dt
import hashlib
import json
import operator
from pathlib import Path
import resource
import re
import shutil
import sqlite3
import struct
import sys
import threading
import time

import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE.parent/'residual_cascade'))
sys.path.insert(0, str(ROOT/'scripts'))
from category_truth import CudaPedantic, merge_topk
from fissiondb.text import _match
from bench_hybrid import digest, identity, save, exclusive, rrf_reference

MISSING = np.uint32(0xffffffff)
TOP_K = 100
EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)


def integer(value):
    if isinstance(value, (bool, np.bool_)):
        raise ValueError('Boolean metadata bounds are not integers')
    try:
        result = operator.index(value)
    except TypeError:
        raise ValueError('Metadata integer bound required') from None
    if not -(1 << 63) <= result < (1 << 63):
        raise ValueError('Metadata bound outside int64')
    return result


def timestamp(value):
    """Independent UTC conversion, preserving pre-epoch microseconds exactly."""
    if isinstance(value, str):
        if re.search(r'[.,]\d{7}', value):
            raise ValueError('Timestamp precision exceeds microseconds')
        parsed = dt.datetime.fromisoformat(value[:-1]+'+00:00' if value.endswith('Z') else value)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError('Timestamp needs an explicit timezone')
        delta = parsed.astimezone(dt.timezone.utc)-EPOCH
        return integer(delta.days*86400_000_000+delta.seconds*1_000_000+delta.microseconds)
    return integer(value)


def predicate_mask(where, columns, present, fields):
    """Literal AND semantics, independent of native/SQL predicate encoders."""
    if not isinstance(where, dict) or not columns:
        raise ValueError('An object predicate and raw columns are required')
    size = len(next(iter(columns.values())))
    if any(len(values) != size for values in columns.values()):
        raise ValueError('Raw metadata columns have inconsistent lengths')
    result = np.ones(size, dtype=bool)
    for name, condition in where.items():
        if name not in fields or name not in columns:
            raise ValueError('Unknown metadata field: '+str(name))
        field, values = fields[name], columns[name]
        if field['kind'] == 'category':
            valid = values != MISSING
            if name in present:
                valid &= present[name]
            if isinstance(condition, dict):
                if set(condition) == {'eq'}:
                    wanted = [condition['eq']]
                elif set(condition) == {'in'} and isinstance(condition['in'], (list, tuple)):
                    wanted = list(condition['in'])
                elif set(condition) == {'exists'} and condition['exists'] is True:
                    result &= valid
                    continue
                else:
                    raise ValueError('Unsupported category predicate')
            else:
                wanted = list(condition) if isinstance(condition, (list, tuple)) else [condition]
            mapping = field.get('category_map', {})
            codes = []
            for value in wanted:
                if not isinstance(value, (str, int)) or isinstance(value, bool):
                    raise ValueError('Category labels must be scalar strings or integers')
                if value in mapping:
                    codes.append(mapping[value])
            result &= valid & np.isin(values, np.asarray(codes, '<u4'))
        elif field['kind'] in ('timestamp', 'int64'):
            valid = present.get(name)
            if valid is None:
                valid = np.ones(size, dtype=bool)
            if len(valid) != size:
                raise ValueError('Raw presence column length mismatch')
            result &= valid
            condition = condition if isinstance(condition, dict) else {'eq': condition}
            scalar = timestamp if field['kind'] == 'timestamp' else integer
            for operation, bound in condition.items():
                if operation == 'range':
                    if not isinstance(bound, (tuple, list)) or len(bound) != 2:
                        raise ValueError('A range needs two bounds')
                    result &= (values >= scalar(bound[0])) & (values <= scalar(bound[1]))
                elif operation in ('gt', '>'):
                    result &= values > scalar(bound)
                elif operation in ('gte', '>='):
                    result &= values >= scalar(bound)
                elif operation in ('lt', '<'):
                    result &= values < scalar(bound)
                elif operation in ('lte', '<='):
                    result &= values <= scalar(bound)
                elif operation in ('eq', '=='):
                    result &= values == scalar(bound)
                else:
                    raise ValueError('Unsupported ordered predicate')
        else:
            raise ValueError('Unsupported raw field kind')
    return result


def load_inputs(study):
    """Load a verified study and readonly raw columns, without GPU initialization.

    Returns(preparation_report, panel_rows, ordered_cases, columns). Each columns
    item has values/present readonly memmaps, kind, category_map and metadata.
    Hashing large database files is the preparation/controller's responsibility;
    this inexpensive opening path verifies identities and small manifest hashes.
    """
    study = Path(study).resolve()
    prep = json.loads((study/'report.json').read_text())
    if not (prep['verified'] and prep['sql_raw_verified'] and prep['source_unchanged']):
        raise ValueError('Filtered metadata preparation is not verified')
    for name in ('fields', 'cases', 'panel'):
        if digest(study/(name+'.json')) != prep[name+'_sha256']:
            raise ValueError('Filtered '+name+'manifest changed')
    base = study/'base.f16bin'
    if identity(base) != prep['base_identity']:
        raise ValueError('Filtered vector base identity changed')
    database = prep['database']
    if identity(database['path']) != database['identity']:
        raise ValueError('Filtered text database identity changed')
    field_data = json.loads((study/'fields.json').read_text())
    rows = json.loads((study/'panel.json').read_text())['queries']
    if (len(rows) != 80 or len({r['id'] for r in rows}) != 80
            or sum(r['split'] == 'calibration' for r in rows) != 16
            or sum(r['split'] == 'validation' for r in rows) != 64):
        raise ValueError('Expected the reused16cal/64val panel')
    cases = ordered_cases(json.loads((study/'cases.json').read_text())['cases'], [r['id'] for r in rows])
    columns = {}
    for field in field_data['fields']:
        name, kind = field['name'], field['kind']
        if name in columns or kind not in ('category', 'timestamp', 'int64'):
            raise ValueError('Duplicate or unsupported raw metadata field')
        path = Path(field['path'])
        path = path if path.is_absolute() else study/path
        presence = Path(field['presence'])
        presence = presence if presence.is_absolute() else study/presence
        dtype = '<u4' if kind == 'category' else '<i8'
        if field['dtype'] != dtype or path.stat().st_size != prep['documents']*np.dtype(dtype).itemsize or presence.stat().st_size != prep['documents']:
            raise ValueError('Raw metadata dtype or file size mismatch')
        declared = prep['columns'][name]
        if path.resolve() != Path(declared['raw_values']).resolve() or presence.resolve() != Path(declared['raw_validity']).resolve():
            raise ValueError('Raw metadata paths disagree with preparation')
        mapping = field_data['category_maps'].get(name, {})
        if kind == 'category':
            if (len(mapping) != field['cardinality'] or len(set(mapping.values())) != len(mapping)
                    or any(not isinstance(label, str) or not 0 <= integer(code) < field['cardinality']
                           for label, code in mapping.items())):
                raise ValueError('Invalid category value mapping')
        metadata = dict(field, path=str(path), presence_path=str(presence), category_map=mapping)
        columns[name] = dict(values=np.memmap(path, mode='r', dtype=dtype),
            present=np.memmap(presence, mode='r', dtype='u1'), kind=kind,
            category_map=mapping, metadata=metadata)
    if set(columns) != set(prep['columns']):
        raise ValueError('Raw field declarations disagree with preparation')
    return prep, rows, cases, columns


def oracle_mask(where, columns, ids=None):
    """Raw-data predicate oracle; optional IDs avoid a full mask during search."""
    selected = slice(None) if ids is None else np.asarray(ids, dtype=np.int64)
    if ids is not None and (selected.ndim != 1 or np.any(selected < 0)
            or np.any(selected >= len(next(iter(columns.values()))['values']))):
        raise ValueError('Oracle document IDs are outside the aligned corpus')
    values = {name: field['values'][selected] for name, field in columns.items()}
    present = {name: field['present'][selected].astype(bool) for name, field in columns.items()}
    return predicate_mask(where, values, present, {name: field['metadata'] for name, field in columns.items()})


def memory():
    status = Path('/proc/self/status').read_text()
    result = dict(rss_bytes=int(status.split('VmRSS:')[1].split()[0])*1024,
                  maxrss_bytes=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024)
    group = next(line.split('::', 1)[1] for line in Path('/proc/self/cgroup').read_text().splitlines()
                 if line.startswith('0::'))
    directory = Path('/sys/fs/cgroup')/group.lstrip('/')
    for name in ('memory.current', 'memory.peak', 'memory.max', 'memory.swap.max', 'memory.events'):
        result[name] = (directory/name).read_text().strip()
    return result


def preparation_limit():
    state = memory()
    events = dict(line.split() for line in state['memory.events'].splitlines())
    if (not 7_990_000_000 <= int(state['memory.max']) <= 8_000_000_000
            or state['memory.swap.max'] != '0' or int(events['oom']) or int(events['oom_kill'])):
        raise RuntimeError('GT preparation requires an8GB cgroup without swap or OOM')
    return state


def report_progress(output, phase, **details):
    data = dict(phase=phase, **details)
    save(Path(output)/(phase+'-progress.json'), data)
    print(json.dumps(data), flush=True)


def ordered_cases(cases, query_ids):
    """Require the complete declared panel; never drop a difficult predicate."""
    if not cases or len({case['id'] for case in cases}) != len(cases):
        raise ValueError('Case IDs must be unique')
    result = []
    for case in cases:
        rows = case['queries']
        if len(rows) != len(query_ids) or len({row['query_id'] for row in rows}) != len(rows):
            raise ValueError('Each case must cover every query exactly once')
        lookup = {row['query_id']: row for row in rows}
        if set(lookup) != set(query_ids):
            raise ValueError('Case/query panel mismatch')
        result.append(dict(case, queries=[lookup[q] for q in query_ids]))
    return result


def exhaustive(base, queries, fields, cases, *, block_rows=8192, backend='cuda', progress=None):
    """One streaming base scan and one matrix score per block for all masks."""
    base = Path(base)
    with base.open('rb') as stream:
        header = stream.read(8)
    if len(header) != 8:
        raise ValueError('Truncated base header')
    n, dimension = struct.unpack('<II', header)
    if not n or base.stat().st_size != 8+n*dimension*2:
        raise ValueError('Invalid vector base shape')
    qraw = np.asarray(queries, 'f4')
    if (backend not in ('cuda', 'cpu') or block_rows < 1 or qraw.ndim != 2
            or qraw.shape[1] != dimension or not len(qraw) or not np.isfinite(qraw).all()
            or any(len(case['queries']) != len(qraw) for case in cases)):
        raise ValueError('Invalid exhaustive reference configuration')
    arithmetic = np.float32 if backend == 'cuda' else np.float64
    q = qraw.astype(arithmetic)
    norms = np.linalg.norm(q, axis=1, keepdims=True)
    if np.any(norms <= 0) or not np.isfinite(norms).all():
        raise ValueError('Invalid query norm')
    q /= norms
    paths = {name: Path(field['path']) for name, field in fields.items()}
    presence_paths = {name: Path(field['presence_path']) for name, field in fields.items() if field.get('presence_path')}
    for name, path in paths.items():
        width = 4 if fields[name]['kind'] == 'category' else 8
        if path.stat().st_size != n*width:
            raise ValueError('Wrong raw metadata column size')
    if any(path.stat().st_size != n for path in presence_paths.values()):
        raise ValueError('Wrong raw metadata presence size')
    before = {str(path): identity(path) for path in [base, *paths.values(), *presence_paths.values()]}
    shape = len(cases), len(q), TOP_K
    ids = np.full(shape, MISSING, '<u4')
    scores = np.full(shape, -np.inf, arithmetic)
    counts = np.zeros(shape[:2], '<u8')
    mask_hashes = [[hashlib.sha256() for _ in q] for _ in cases]
    raw_hashes = {name: hashlib.sha256() for name in paths}
    present_hashes = {name: hashlib.sha256() for name in presence_paths}
    base_hash = hashlib.sha256()
    predicates = [[json.dumps(row['where'], sort_keys=True, separators=(',', ':')) for row in case['queries']]
                  for case in cases]
    gpu = CudaPedantic(q, block_rows, dimension) if backend == 'cuda' else None
    started, max_error, score_calls = time.perf_counter(), 0., 0
    try:
        with ExitStack() as stack:
            stream = stack.enter_context(base.open('rb', buffering=0))
            base_hash.update(stream.read(8))
            raw_streams = {name: stack.enter_context(path.open('rb', buffering=0)) for name, path in paths.items()}
            present_streams = {name: stack.enter_context(path.open('rb', buffering=0)) for name, path in presence_paths.items()}
            for offset in range(0, n, block_rows):
                size = min(block_rows, n-offset)
                raw = stream.read(size*dimension*2)
                if len(raw) != size*dimension*2:
                    raise ValueError('Truncated vector block')
                base_hash.update(raw)
                original = np.frombuffer(raw, '<f2').reshape(size, dimension)
                if not np.isfinite(original).all():
                    raise ValueError('Nonfinite stored vector')
                x = original.astype(arithmetic)
                # Crucial: stored f16rows remain unchanged, unlike cosine renormalization.
                values = gpu.score(x) if gpu else q @ x.T
                score_calls += 1
                if offset == 0 or offset//block_rows % 32 == 0:
                    q64 = qraw[:8].astype('f8')
                    q64 /= np.linalg.norm(q64, axis=1, keepdims=True)
                    expected = q64 @ original[:128].astype('f8').T
                    error = float(np.max(np.abs(values[:8, :128]-expected)))
                    max_error = max(max_error, error)
                    if error > 2e-6:
                        raise RuntimeError('Dense arithmetic differs from the independent float64 spot check')
                columns, present = {}, {}
                for name, raw_stream in raw_streams.items():
                    dtype = '<u4' if fields[name]['kind'] == 'category' else '<i8'
                    data = raw_stream.read(size*np.dtype(dtype).itemsize)
                    if len(data) != size*np.dtype(dtype).itemsize:
                        raise ValueError('Truncated raw metadata block')
                    raw_hashes[name].update(data)
                    columns[name] = np.frombuffer(data, dtype)
                for name, present_stream in present_streams.items():
                    data = present_stream.read(size)
                    if len(data) != size:
                        raise ValueError('Truncated raw presence block')
                    present_hashes[name].update(data)
                    valid = np.frombuffer(data, 'u1')
                    if np.any(valid > 1):
                        raise ValueError('Presence bytes must be0or1')
                    present[name] = valid.astype(bool)
                positions_cache = {}
                for ci, case in enumerate(cases):
                    for qi, row in enumerate(case['queries']):
                        key = predicates[ci][qi]
                        if key not in positions_cache:
                            positions_cache[key] = np.flatnonzero(predicate_mask(row['where'], columns, present, fields))
                        positions = positions_cache[key]
                        counts[ci, qi] += len(positions)
                        if len(positions):
                            global_ids = (positions+offset).astype('<u4')
                            mask_hashes[ci][qi].update(global_ids.tobytes())
                            ids[ci, qi], scores[ci, qi] = merge_topk(ids[ci, qi], scores[ci, qi],
                                global_ids, values[qi, positions], TOP_K)
                if offset//block_rows % 16 == 0 or offset+size == n:
                    for f in (stream, *raw_streams.values(), *present_streams.values()):
                        os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
                    if progress:
                        progress(rows=offset+size, total=n, seconds=time.perf_counter()-started)
    finally:
        if gpu:
            gpu.close()
    if before != {path: identity(path) for path in before}:
        raise RuntimeError('Dense reference source changed')
    for name, h in raw_hashes.items():
        if h.hexdigest() != fields[name]['sha256']:
            raise RuntimeError('Raw metadata SHA256 mismatch')
    for name, h in present_hashes.items():
        if h.hexdigest() != fields[name]['presence_sha256']:
            raise RuntimeError('Presence SHA256 mismatch')
    columns = {name: np.memmap(path, mode='r', dtype='<u4' if fields[name]['kind'] == 'category' else '<i8')
               for name, path in paths.items()}
    present = {name: np.memmap(path, mode='r', dtype='u1') for name, path in presence_paths.items()}
    for ci, case in enumerate(cases):
        for qi, row in enumerate(case['queries']):
            count = int(counts[ci, qi])
            if count != row['eligible_count'] or mask_hashes[ci][qi].hexdigest() != row['eligible_ids_sha256']:
                raise RuntimeError('Independent eligible set differs from metadata preparation')
            keep = min(count, TOP_K)
            found = ids[ci, qi, :keep]
            if (len(set(map(int, found))) != keep or np.any(found >= n)
                    or not np.isfinite(scores[ci, qi, :keep]).all()
                    or np.any(ids[ci, qi, keep:] != MISSING)
                    or not np.isneginf(scores[ci, qi, keep:]).all()):
                raise RuntimeError('Invalid or padded dense reference result')
            if keep and not predicate_mask(row['where'], {name: values[found] for name, values in columns.items()},
                    {name: values[found].astype(bool) for name, values in present.items()}, fields).all():
                raise RuntimeError('Dense reference returned an ineligible ID')
    return ids, scores, counts, dict(rows=n, dimension=dimension, queries=len(q), cases=len(cases),
        source=before, source_unchanged=True, base_sha256=base_hash.hexdigest(),
        metadata_sha256={name: h.hexdigest() for name, h in raw_hashes.items()},
        presence_sha256={name: h.hexdigest() for name, h in present_hashes.items()},
        metric='dot(normalized query, stored float16 row), no document renormalization',
        arithmetic='FP32 cuBLAS PEDANTIC; TF32 disabled' if gpu else 'CPUfloat64',
        max_error_vs_float64=max_error, score_calls=score_calls, block_rows=block_rows,
        eligible_set_hashes=[[h.hexdigest() for h in row] for row in mask_hashes],
        seconds=time.perf_counter()-started)


class RawFilteredFTS:
    """Exact global BM25, restricted by independently materialized raw ID sets.

    Only literal query tokenization is shared with the public API. Metadata
    predicates never pass through its SQL/native encoders. TEMP tables do not
    change the FTS corpus, its document frequencies or average document length.
    """
    def __init__(self, path, columns, generation):
        self.connection = sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',
            uri=True, isolation_level=None, check_same_thread=False, cached_statements=8)
        self.connection.execute('PRAGMA cache_size=-32768')
        self.connection.execute('PRAGMA mmap_size=0')
        self.connection.execute('PRAGMA temp_store=FILE')
        self.columns, self.tables, self.serial = columns, {}, 0
        self.generation = int(self.connection.execute("SELECT value FROM config WHERE key='generation'").fetchone()[0])
        if self.generation != generation:
            self.close()
            raise ValueError('Text generation differs from the aligned preparation')

    def close(self):
        self.connection.close()

    def table(self, where, count, expected_hash):
        if not where:
            return None
        key = json.dumps(where, sort_keys=True, separators=(',', ':'))
        cacheable = all(self.columns[name]['kind'] == 'category' for name in where)
        if key in self.tables:
            name, saved_count, saved_hash = self.tables[key]
            if (saved_count, saved_hash) != (count, expected_hash):
                raise ValueError('Identical predicates disagree on eligible IDs')
            return name
        ids = np.flatnonzero(oracle_mask(where, self.columns)).astype('<u4')
        if len(ids) != count or hashlib.sha256(ids.tobytes()).hexdigest() != expected_hash:
            raise ValueError('Raw FTS eligible set differs from dense/preparation reference')
        if cacheable:
            # Only repeated categorical predicates are cached. Explicit bounds
            # also keep this oracle safe on a different future query panel.
            while self.tables and (len(self.tables) >= 128 or sum(row[1] for row in self.tables.values())+count > 2_000_000):
                old_key = next(iter(self.tables))
                old_table, _, _ = self.tables.pop(old_key)
                self.connection.execute('DROP TABLE '+old_table)
            name = 'allowed_'+str(self.serial)
            self.serial += 1
        else:
            name = 'allowed_work'
            self.connection.execute('DROP TABLE IF EXISTS '+name)
        self.connection.execute('CREATE TEMP TABLE '+name+' (id INTEGER PRIMARY KEY)')
        self.connection.execute('BEGIN')
        try:
            self.connection.executemany('INSERT INTO '+name+' VALUES (?)', ((int(i),) for i in ids))
            self.connection.execute('COMMIT')
        except BaseException:
            self.connection.execute('ROLLBACK')
            raise
        if cacheable:
            self.tables[key] = name, count, expected_hash
        return name

    @staticmethod
    def sql(table):
        # IN gives FTS a rowid constraint and can redo MATCH for each of 500k
        # IDs. EXISTS keeps one MATCH stream with exact TEMP primary-key lookups.
        suffix = '' if table is None else ' AND EXISTS (SELECT 1 FROM temp.'+table+' AS a WHERE a.id=postings.rowid)'
        return 'SELECT rowid,-rank FROM postings WHERE postings MATCH ?'+suffix+' ORDER BY rank,rowid LIMIT ?'

    def search(self, text, table, timeout):
        if not np.isfinite(timeout) or timeout <= 0:
            raise ValueError('Positive finite FTS deadline required')
        expression = _match(text, 'any')
        expired = threading.Event()
        deadline = time.monotonic()+timeout
        def progress():
            if time.monotonic() >= deadline:
                expired.set()
                return 1
            return 0
        def interrupt():
            expired.set()
            self.connection.interrupt()
        self.connection.set_progress_handler(progress, 1000)
        timer = threading.Timer(timeout, interrupt)
        timer.daemon = True
        started = time.perf_counter()
        timer.start()
        try:
            # Restriction is evaluated before ORDER BY/LIMIT, never postfiltered.
            hits = [] if not expression else self.connection.execute(self.sql(table), (expression, TOP_K)).fetchall()
            if expired.is_set():
                raise TimeoutError('Deadline expired before completion')
            return dict(status='ok', ids=[int(r[0]) for r in hits], scores=[r[1] for r in hits],
                seconds=time.perf_counter()-started,
                stats=dict(backend='sqlite-fts5-bm25', generation=self.generation,
                           predicate_source='independent raw metadata TEMP IDs', global_corpus_statistics=True))
        except Exception as error:
            return dict(status='timeout' if expired.is_set() else 'error',
                seconds=time.perf_counter()-started, error=type(error).__name__+': '+str(error))
        finally:
            timer.cancel()
            timer.join()
            self.connection.set_progress_handler(None, 0)


def source_snapshot(study, prep, columns):
    paths = [study/name for name in ('report.json', 'panel.json', 'cases.json', 'fields.json', 'base.f16bin')]
    paths.append(Path(prep['database']['path']))
    paths += [Path(field['metadata'][name]) for field in columns.values() for name in ('path', 'presence_path')]
    for field in prep['columns'].values():
        paths.append(Path(field['native_path']))
    if prep.get('pages'):
        paths.append(Path(prep['pages']))
    paths += [study/'cascade256-subset'/name for name in ('meta.bin', 'prefix.bin', 'suffix.bin')]
    return {str(path): identity(path) for path in paths}


def freeze_sources(output):
    """Archive every loaded project Python module used by this exact GT run."""
    paths = {Path(__file__).resolve()}
    for module in tuple(sys.modules.values()):
        filename = getattr(module, '__file__', None)
        if filename:
            path = Path(filename).resolve()
            if path.is_relative_to(ROOT) and path.suffix == '.py':
                paths.add(path)
    target = output/'source-snapshot'
    target.mkdir()
    report = {}
    for path in sorted(paths):
        copy = target/path.relative_to(ROOT)
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, copy)
        expected = digest(path)
        if digest(copy) != expected:
            raise RuntimeError('GT source changed while freezing its snapshot')
        report[str(path)] = dict(identity=identity(path), sha256=expected, snapshot=str(copy))
    return report


def run(study, *, block_rows=8192, fts_timeout=120.):
    study = Path(study).resolve()
    before_memory = preparation_limit()
    os.sched_setaffinity(0, {17})
    if not np.isfinite(fts_timeout) or fts_timeout <= 0:
        raise ValueError('Positive finite FTS deadline required')
    prep, panel, cases, columns = load_inputs(study)
    if [case['id'] for case in cases] != ['unfiltered', 'cat50', 'cat1', 'date1', 'date01', 'cat_and_date']:
        raise ValueError('This campaign requires all six declared cases in order')
    source = source_snapshot(study, prep, columns)
    output = study/'truth'
    output.mkdir(exist_ok=False)
    code_sources = freeze_sources(output)
    exclusive(output/'started.json', dict(source=source, source_code_sha256=digest(__file__),
        code_sources=code_sources, block_rows=block_rows, fts_timeout=fts_timeout, preparation_memory=before_memory))
    raw_query = np.asarray([row['emb'] for row in panel], '<f4')
    started = time.perf_counter()
    ids, scores, counts, dense_report = exhaustive(study/'base.f16bin', raw_query,
        {name: field['metadata'] for name, field in columns.items()}, cases,
        block_rows=block_rows, progress=lambda **kw: report_progress(output, 'dense', **kw))
    if dense_report['base_sha256'] != prep['base_sha256'] or dense_report['rows'] != prep['documents']:
        raise RuntimeError('Dense base differs from the verified aligned corpus')
    normalized = raw_query/np.linalg.norm(raw_query, axis=1, keepdims=True)
    np.savez(output/'dense-truth.npz', ids=ids, scores=scores.astype('<f4'),
        eligible_counts=counts, result_counts=np.minimum(counts, TOP_K),
        query_ids=np.asarray([str(row['id']) for row in panel]), case_ids=np.asarray([case['id'] for case in cases]),
        splits=np.asarray([row['split'] for row in panel]), queries=normalized)
    dense_report.update(verified=True, complete=True, source_unchanged=True,
        truth_sha256=digest(output/'dense-truth.npz'), memory=preparation_limit())
    exclusive(output/'dense-truth.json', dense_report)
    report_progress(output, 'dense', complete=True, seconds=dense_report['seconds'])
    records, failures = [], []
    exact = RawFilteredFTS(prep['database']['path'], columns, prep['text_generation'])
    try:
        with (output/'lexical-reference.jsonl').open('x') as stream:
            for ci, case in enumerate(cases):
                for qi, (query, predicate) in enumerate(zip(panel, case['queries'])):
                    count = int(counts[ci, qi])
                    keep = min(count, TOP_K)
                    record = dict(case=case['id'], query_id=str(query['id']), id=str(query['id']),
                        split=query['split'], text=query['text'], where=predicate['where'],
                        eligible_count=count, eligible_ids_sha256=predicate['eligible_ids_sha256'],
                        dense=dict(ids=ids[ci, qi, :keep].tolist(), scores=scores[ci, qi, :keep].tolist()))
                    table = exact.table(predicate['where'], count, predicate['eligible_ids_sha256'])
                    lexical = exact.search(query['text'], table, fts_timeout)
                    record.update(status=lexical['status'], lexical=lexical)
                    if lexical['status'] == 'ok':
                        found = lexical['ids']
                        if (len(found) > keep or len(found) != len(set(found))
                                or not np.isfinite(lexical['scores']).all()
                                or not oracle_mask(predicate['where'], columns, found).all()):
                            raise RuntimeError('FTS5 returned invalid or ineligible IDs')
                        fused_ids, fused_scores = rrf_reference(found, record['dense']['ids'])
                        record['rrf'] = dict(ids=fused_ids, scores=fused_scores)
                    else:
                        failures.append(dict(case=case['id'], query_id=str(query['id']), **lexical))
                    records.append(record)
                    stream.write(json.dumps(record, allow_nan=False)+'\n')
                    stream.flush()
                    report_progress(output, 'lexical', completed=len(records), total=len(cases)*len(panel),
                        case=case['id'], query_id=str(query['id']), status=record['status'], seconds=lexical['seconds'])
    finally:
        exact.close()
    after = source_snapshot(study, prep, columns)
    unchanged = source == after
    code_unchanged = all(identity(path) == entry['identity'] and digest(path) == entry['sha256']
                         for path, entry in code_sources.items())
    # The database has only been opened in mode=ro. A full digest also guards its
    # content, beyond the identity checks used by timed workers.
    database_hash = digest(prep['database']['path'])
    if database_hash != prep['database']['sha256']:
        unchanged = False
    result = dict(verified=not failures and unchanged and code_unchanged, complete=len(records) == len(cases)*len(panel) and not failures,
        source_unchanged=unchanged, source=source, documents=prep['documents'], text_generation=prep['text_generation'],
        code_sources=code_sources, code_unchanged=code_unchanged,
        rank_window=100, rank_constant=60, top_k=10, queries=records, failures=failures,
        hashes=dict(preparation=digest(study/'report.json'), panel=digest(study/'panel.json'),
            cases=digest(study/'cases.json'), fields=digest(study/'fields.json'),
            dense_truth_npz=digest(output/'dense-truth.npz'), dense_truth_report=digest(output/'dense-truth.json'),
            database=database_hash, source_code=digest(__file__)),
        predicate_oracle='Independent raw metadata masks; SQL TEMP eligible IDs, not engine filter encoders',
        lexical_statistics='Global1M corpus N/DF/avgdl, filtered before top100',
        query_panel_reused=True, quality_caveat='Agreement with finite-window exact RRF, not general RAG relevance',
        seconds=time.perf_counter()-started, memory=preparation_limit())
    exclusive(output/'reference.json', result)
    report_progress(output, 'reference', complete=result['complete'], verified=result['verified'], failures=len(failures))
    if not result['verified']:
        raise RuntimeError('Filtered reference incomplete or source changed; timed benchmark is forbidden')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--study', required=True, type=Path)
    parser.add_argument('--block-rows', type=int, default=8192)
    parser.add_argument('--fts-timeout', type=float, default=120.)
    args = parser.parse_args()
    run(args.study, block_rows=args.block_rows, fts_timeout=args.fts_timeout)


if __name__ == '__main__':
    main()
