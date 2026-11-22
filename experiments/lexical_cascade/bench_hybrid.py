#!/usr/bin/env python3
"""Bounded, reproducible BM25 + immutable-cascade RRF experiment.

The reference is RRF over two independently exhaustive *top-100 windows*.
Agreement with that reference is not a measure of general RAG relevance. Only
calibration queries select the probe budget; validation never changes it.
Nothing is compiled, rebuilt or launched implicitly by this module.
"""
import os
os.environ.update(OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1')
import argparse
import fcntl
import hashlib
import json
import math
from pathlib import Path
import random
import resource
import statistics
import sys
import time

import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT/'scripts'))
sys.path.insert(0, str(HERE.parent/'residual_cascade'))
from fissiondb import TextIndex
from hybrid_api import StaticCascadeQuery

MEMORY_LIMIT = 1_000_000_000
CACHE_BYTES = 32*1024**2
WINDOW, TOP_K, RRF_CONSTANT, POOL, RERANK = 100, 10, 60, 4000, 400
PROBES = (768, 1536, 3072, 6144, 12288)
TARGET = .98


def digest(path):
    value = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024*1024), b''):
            value.update(block)
    return value.hexdigest()


def identity(path):
    stat = Path(path).stat()
    return dict(device=stat.st_dev, inode=stat.st_ino, size=stat.st_size,
                mtime_ns=stat.st_mtime_ns)


def exclusive(path, value):
    with Path(path).open('x') as stream:
        json.dump(value, stream, indent=2, allow_nan=False)
        stream.write('\n')


def save(path, value):
    path = Path(path)
    temporary = path.with_suffix(path.suffix+'.tmp')
    with temporary.open('w') as stream:
        json.dump(value, stream, indent=2, allow_nan=False)
        stream.write('\n')
    temporary.replace(path)


def resources():
    result = dict(maxrss_bytes=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024)
    status = Path('/proc/self/status').read_text()
    result['rss_bytes'] = int(status.split('VmRSS:')[1].split()[0])*1024
    group = next(line.split('::', 1)[1] for line in Path('/proc/self/cgroup').read_text().splitlines()
                 if line.startswith('0::'))
    directory = Path('/sys/fs/cgroup')/group.lstrip('/')
    for name in ('memory.current', 'memory.peak', 'memory.max', 'memory.swap.max', 'memory.events'):
        result[name] = (directory/name).read_text().strip()
    stats = dict(line.split() for line in (directory/'memory.stat').read_text().splitlines())
    result['cgroup_memory_stat'] = {key: int(value) for key, value in stats.items()}
    return result


def check_resources():
    result = resources()
    events = dict(line.split() for line in result['memory.events'].splitlines())
    if (not 990_000_000 <= int(result['memory.max']) <= MEMORY_LIMIT
            or result['memory.swap.max'] != '0'
            or int(result['memory.peak']) > int(result['memory.max'])
            or int(events['oom']) or int(events['oom_kill'])):
        raise RuntimeError('A 1 GB total cgroup, zero swap and zero OOM are required')
    return result


def io_bytes():
    return int(dict(line.split(':', 1) for line in Path('/proc/self/io').read_text().splitlines())['read_bytes'])


def percentile(values, fraction):
    if not values:
        return None
    values = sorted(values)
    at = (len(values)-1)*fraction
    low = int(at)
    high = min(low+1, len(values)-1)
    return values[low]+(values[high]-values[low])*(at-low)


def distribution(values):
    values = list(values)
    return dict(p50=statistics.median(values) if values else None,
                p95=percentile(values, .95), mean=statistics.mean(values) if values else None)


def rrf_reference(lexical, dense, top_k=TOP_K, constant=RRF_CONSTANT):
    """Independent explicit rank-sum oracle, with document-ID tie breaking."""
    scores = {}
    for ranking in (lexical, dense):
        if len(ranking) != len(set(ranking)):
            raise ValueError('Duplicate document in a reference window')
        for rank, document in enumerate(ranking, 1):
            document = int(document)
            scores[document] = scores.get(document, 0.0)+1.0/(constant+rank)
    ids = sorted(scores, key=lambda document: (-scores[document], document))[:top_k]
    return ids, [scores[document] for document in ids]


def recall(found, truth):
    if not truth:
        return 1.0 if not found else 0.0
    return len(set(found).intersection(truth))/len(truth)


def checked_ranking(ids, scores, documents, maximum):
    ids, scores = list(map(int, ids)), list(map(float, scores))
    if (len(ids) != len(scores) or len(ids) > maximum or len(set(ids)) != len(ids)
            or any(not 0 <= i < documents for i in ids)
            or any(not math.isfinite(v) for v in scores)):
        raise RuntimeError('Malformed retrieval result')
    return ids, scores


def inputs(study):
    return [study/name for name in ('text.db', 'base.f16bin', 'report.json', 'panel.json',
        'dense-truth.npz', 'dense-truth.json', 'cascade256-subset/meta.bin',
        'cascade256-subset/prefix.bin', 'cascade256-subset/suffix.bin')]


def load_study(study):
    preparation = json.loads((study/'report.json').read_text())
    panel_path, truth_path = study/'panel.json', study/'dense-truth.npz'
    raw = json.loads(panel_path.read_text())
    metadata = json.loads((study/'dense-truth.json').read_text())
    if not (preparation['complete'] and preparation['verified_alignment']
            and preparation['source_unchanged'] and metadata['source_unchanged']):
        raise ValueError('Unverified aligned corpus or dense reference')
    if (raw['preparation_sha256'] != digest(study/'report.json')
            or metadata['panel_sha256'] != digest(panel_path)
            or metadata['truth_sha256'] != digest(truth_path)
            or metadata['base_sha256'] != preparation['vectors']['sha256']):
        raise ValueError('Panel/reference hashes disagree with preparation')
    for path, expected in preparation['output_identities'].items():
        if identity(path) != expected:
            raise ValueError('Prepared output changed: '+path)
    for path, expected in metadata['source'].items():
        if identity(path) != expected:
            raise ValueError('Dense reference source changed: '+path)
    rows = raw['queries']
    if (len(rows) != 80 or len({r['id'] for r in rows}) != 80
            or sum(r['split'] == 'calibration' for r in rows) != 16
            or sum(r['split'] == 'validation' for r in rows) != 64
            or preparation['documents'] != 1_000_000 or metadata['top_k'] != WINDOW):
        raise ValueError('Unexpected fixed benchmark panel')
    with np.load(truth_path, allow_pickle=False) as archive:
        arrays = {key: archive[key] for key in archive.files}
    if ([str(q) for q in arrays['query_ids']] != [r['id'] for r in rows]
            or arrays['ids'].shape != (80, WINDOW)
            or arrays['scores'].shape != (80, WINDOW)
            or not np.array_equal(arrays['queries'], np.asarray([r['emb'] for r in rows], 'f4'))):
        raise ValueError('Panel/query vectors disagree with exhaustive reference')
    dense = {}
    for row, ids, scores in zip(rows, arrays['ids'], arrays['scores']):
        ids, scores = checked_ranking(ids, scores, preparation['documents'], WINDOW)
        if len(ids) != WINDOW:
            raise ValueError('Incomplete dense reference')
        dense[row['id']] = dict(ids=ids, scores=scores)
    rows = [{k: v for k, v in row.items() if k not in ('qrels', 'emb')} |
            {'vector': np.ascontiguousarray(arrays['queries'][i], 'f4')}
            for i, row in enumerate(rows)]
    return preparation, rows, dense, {str(path): identity(path) for path in inputs(study)}


def no_wal(database):
    path = Path(str(database)+'-wal')
    if path.exists() and path.stat().st_size:
        raise RuntimeError('Private text snapshot has a nonempty WAL')


def unchanged(source):
    if {path: identity(path) for path in source} != source:
        raise RuntimeError('A frozen benchmark input changed')


def verified_text(index, preparation):
    stats = index.stats()
    if (stats['documents'] != preparation['documents']
            or stats['generation'] != preparation['text_generation']
            or not stats['block_max_wand']):
        raise RuntimeError('Wrong lexical snapshot or stale BMW projection')
    return stats


def imported_lexical(path, database, panel):
    if path is None:
        return {}
    raw = json.loads(path.read_text())
    if raw.get('kind') != 'Exact FTS5 BM25 top100 on fixed text snapshot':
        raise ValueError('Imported lexical oracle must explicitly declare exhaustive top100')
    if raw['database'] != identity(database):
        raise ValueError('Imported lexical reference belongs to another database')
    expected = {r['id']: r for r in panel}
    result = {}
    for row in raw['queries']:
        query = row['query']
        key = str(query.get('id', query.get('key')))
        if key not in expected:
            continue
        if query['text'] != expected[key]['text'] or query.get('where'):
            raise ValueError('Imported lexical reference uses another query or filter')
        ids, scores = checked_ranking(row['ids'], row['scores'], 1_000_000, WINDOW)
        value = dict(ids=ids, scores=scores)
        if key in result and result[key] != value:
            raise ValueError('Conflicting imported lexical oracle')
        result[key] = value
    return result


def make_reference(args):
    check_resources()
    os.sched_setaffinity(0, {args.cpu})
    preparation, panel, dense, source = load_study(args.study)
    target = args.output/'reference.json'
    if target.exists():
        raise FileExistsError(target)
    database = args.study/'text.db'
    no_wal(database)
    lexical = imported_lexical(args.lexical_truth, database, panel)
    imported = set(lexical)
    start = time.perf_counter()
    with TextIndex(database, cache_bytes=CACHE_BYTES, readers=4) as index:
        stats = verified_text(index, preparation)
        for ordinal, query in enumerate(panel):
            key = query['id']
            if key not in lexical:
                ids, scores, details = index.search(query['text'], top_k=WINDOW, backend='fts5', mode='any')
                if details['backend'] != 'sqlite-fts5-bm25':
                    raise RuntimeError('FTS5 oracle silently changed')
                ids, scores = checked_ranking(ids, scores, preparation['documents'], WINDOW)
                lexical[key] = dict(ids=ids, scores=scores)
            save(args.output/'reference-progress.json', dict(done=ordinal+1, total=len(panel), query=key))
        if verified_text(index, preparation) != stats:
            raise RuntimeError('Lexical snapshot changed during reference calculation')
    unchanged(source)
    no_wal(database)
    rows = []
    for query in panel:
        key = query['id']
        ids, scores = rrf_reference(lexical[key]['ids'], dense[key]['ids'])
        rows.append(dict(id=key, split=query['split'], text=query['text'],
            lexical=lexical[key], dense=dense[key], rrf=dict(ids=ids, scores=scores)))
    exclusive(target, dict(queries=rows, documents=preparation['documents'],
        text_generation=preparation['text_generation'], database=source[str(database)],
        panel_sha256=digest(args.study/'panel.json'), dense_truth_sha256=digest(args.study/'dense-truth.npz'),
        imported_sha256=digest(args.lexical_truth) if args.lexical_truth else None,
        imported_queries=len(imported), calculated_queries=len(panel)-len(imported),
        rank_window=WINDOW, rank_constant=RRF_CONSTANT, top_k=TOP_K,
        seconds=time.perf_counter()-start, resources=check_resources(), source_unchanged=True,
        note='Exact fusion of declared FTS5 top100 and exhaustive dense top100 windows; not full-ranking RRF.'))


class ObservedText(TextIndex):
    """Capture the already-computed return value without running a second search."""
    def _search(self, *args, **kwargs):
        result = super()._search(*args, **kwargs)
        self.observed = result
        return result


class ObservedCascade(StaticCascadeQuery):
    def search(self, *args, **kwargs):
        result = super().search(*args, **kwargs)
        self.observed = result
        return result


def direct_descriptors(study):
    expected = {str((study/name).resolve()) for name in
                ('base.f16bin', 'cascade256-subset/prefix.bin', 'cascade256-subset/suffix.bin')}
    found = {}
    for descriptor in Path('/proc/self/fd').iterdir():
        try:
            target = os.readlink(descriptor)
            if target not in expected:
                continue
            flags = fcntl.fcntl(int(descriptor.name), fcntl.F_GETFL)
        except (OSError, ValueError):
            continue
        found.setdefault(target, []).append(dict(fd=int(descriptor.name), flags=flags,
            direct=bool(flags & os.O_DIRECT), read_only=(flags & os.O_ACCMODE) == os.O_RDONLY))
    if (set(found) != expected or any(not r['direct'] or not r['read_only']
                                    for rows in found.values() for r in rows)):
        raise RuntimeError('Cascade files must all be read-only O_DIRECT descriptors')
    return found


def evict_text(index, descriptor):
    start = time.perf_counter()
    for connection in index._connections:
        connection.execute('PRAGMA shrink_memory')
    os.posix_fadvise(descriptor, 0, 0, os.POSIX_FADV_DONTNEED)
    return (time.perf_counter()-start)*1000


def measured(index, cascade, query, oracle, regime, descriptor, lexical_window):
    eviction = evict_text(index, descriptor) if regime == 'evicted' else 0.0
    index.observed = cascade.observed = None
    usage = resource.getrusage(resource.RUSAGE_SELF)
    physical = io_bytes()
    start = time.perf_counter()
    options = dict(top_k=TOP_K, rank_window=WINDOW, rank_constant=RRF_CONSTANT)
    if lexical_window != WINDOW:
        options['lexical_window'] = lexical_window
    ids, scores, stats = index.hybrid_search(cascade, query['vector'], query['text'], **options)
    elapsed = (time.perf_counter()-start)*1000
    after = resource.getrusage(resource.RUSAGE_SELF)
    physical = io_bytes()-physical
    if index.observed is None or cascade.observed is None:
        raise RuntimeError('Hybrid call did not run both independent retrievers')
    lexical_ids, lexical_scores, lexical_stats = index.observed
    dense_ids, dense_scores, dense_stats = cascade.observed
    lexical_ids, lexical_scores = checked_ranking(lexical_ids, lexical_scores, cascade.documents, WINDOW)
    dense_ids, dense_scores = checked_ranking(dense_ids, dense_scores, cascade.documents, WINDOW)
    ids, scores = checked_ranking(ids, scores, cascade.documents, TOP_K)
    if lexical_stats['backend'] != 'block-max-wand-native':
        raise RuntimeError('Hybrid search did not use the native BMW path')
    recomputed = rrf_reference(lexical_ids, dense_ids)
    lexical_exact = (lexical_ids, lexical_scores) == (oracle['lexical']['ids'][:lexical_window], oracle['lexical']['scores'][:lexical_window])
    fusion_exact = (ids, scores) == recomputed
    return dict(query_id=query['id'], split=query['split'], text=query['text'], probes=cascade.probes,
        lexical_window=lexical_window, vector_window=WINDOW, pool=cascade.pool, rerank=cascade.rerank,
        regime=regime, status='ok', ms=elapsed, stats=stats,
        lexical=dict(ids=lexical_ids, scores=lexical_scores),
        dense=dict(ids=dense_ids, scores=dense_scores), rrf=dict(ids=ids, scores=scores),
        lexical_exact=lexical_exact, fusion_exact=fusion_exact,
        dense_recall_at_100=recall(dense_ids, oracle['dense']['ids']),
        rrf_recall_at_10=recall(ids, oracle['rrf']['ids']),
        user_cpu_ms=(after.ru_utime-usage.ru_utime)*1000,
        system_cpu_ms=(after.ru_stime-usage.ru_stime)*1000,
        physical_read_bytes=physical, eviction_ms=eviction, resources=check_resources())


def aggregate(rows):
    if not rows:
        raise ValueError('Cannot summarize an empty benchmark')
    return dict(measurements=len(rows), queries=len({r['query_id'] for r in rows}),
        latency_ms=distribution(r['ms'] for r in rows),
        text_ms=distribution(r['stats']['text']['text_ms'] for r in rows),
        vector_ms=distribution(r['stats']['vector']['total_ms'] for r in rows),
        dense_recall_at_100=distribution(r['dense_recall_at_100'] for r in rows),
        rrf_recall_at_10=distribution(r['rrf_recall_at_10'] for r in rows),
        lexical_all_exact=all(r['lexical_exact'] for r in rows),
        fusion_all_exact=all(r['fusion_exact'] for r in rows),
        query_rss_max=max(r['resources']['rss_bytes'] for r in rows),
        rss_highwater_max=max(r['resources']['maxrss_bytes'] for r in rows),
        cgroup_peak=max(int(r['resources']['memory.peak']) for r in rows),
        cgroup_current_max=max(int(r['resources']['memory.current']) for r in rows),
        cgroup_file_cache_max=max(r['resources']['cgroup_memory_stat']['file'] for r in rows),
        cgroup_anon_max=max(r['resources']['cgroup_memory_stat']['anon'] for r in rows),
        cascade_owned_bytes_max=max(r['stats']['vector']['owned_bytes'] for r in rows),
        prefix_candidates=distribution(r['stats']['vector']['stage1_scored'] for r in rows),
        refined_candidates=distribution(r['stats']['vector']['stage2_scored'] for r in rows),
        cascade_read_bytes=distribution(sum(r['stats']['vector'][key] for key in
            ('stage1_bytes', 'stage2_bytes', 'rerank_bytes')) for r in rows),
        physical_read_bytes=distribution(r['physical_read_bytes'] for r in rows),
        user_cpu_ms=distribution(r['user_cpu_ms'] for r in rows),
        system_cpu_ms=distribution(r['system_cpu_ms'] for r in rows))


def load_reference(args, preparation):
    path = args.output/'reference.json'
    raw = json.loads(path.read_text())
    if (not raw['source_unchanged'] or raw['database'] != identity(args.study/'text.db')
            or raw['panel_sha256'] != digest(args.study/'panel.json')
            or raw['dense_truth_sha256'] != digest(args.study/'dense-truth.npz')
            or raw['text_generation'] != preparation['text_generation']
            or (raw['rank_window'], raw['rank_constant'], raw['top_k']) != (WINDOW, RRF_CONSTANT, TOP_K)):
        raise RuntimeError('Hybrid reference is not bound to this snapshot/configuration')
    reference = {r['id']: r for r in raw['queries']}
    if len(reference) != 80:
        raise ValueError('Incomplete hybrid oracle')
    return reference


def initial_eviction(study):
    """Avoid inheriting uncharged page cache from another benchmark's cgroup."""
    start = time.perf_counter()
    for name in ('text.db', 'base.f16bin', 'cascade256-subset/meta.bin',
                 'cascade256-subset/prefix.bin', 'cascade256-subset/suffix.bin'):
        descriptor = os.open(study/name, os.O_RDONLY)
        try:
            os.posix_fadvise(descriptor, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(descriptor)
    return time.perf_counter()-start


def choose_calibration(attempts):
    """Choose only from the sixteen calibration queries, never validation."""
    baseline_rows = [r for r in attempts if r['lexical_window'] == WINDOW]
    if not baseline_rows:
        raise ValueError('The100/100baseline is obligatory')
    baseline = next((r for r in baseline_rows if r['rrf_recall_at_10']['mean'] >= TARGET), baseline_rows[-1])
    eligible = [r for r in attempts if r['lexical_window'] != WINDOW
                and r['rrf_recall_at_10']['mean'] >= TARGET]
    alternative = min(eligible, key=lambda r: (r['latency_ms']['p50'], r['probes'], r['lexical_window'])) if eligible else None
    def compact(row):
        return None if row is None else dict(probes=row['probes'], lexical_window=row['lexical_window'],
            pool=row.get('pool', POOL), rerank=row.get('rerank', RERANK),
            vector_window=WINDOW, calibration_rrf_recall=row['rrf_recall_at_10']['mean'],
            calibration_p50_ms=row['latency_ms']['p50'], calibration_target_met=row['rrf_recall_at_10']['mean'] >= TARGET)
    return dict(baseline=compact(baseline), alternative=compact(alternative))


def run(args):
    before_open = check_resources()
    os.sched_setaffinity(0, {args.cpu})
    preparation, panel, _, source = load_study(args.study)
    reference = load_reference(args, preparation)
    no_wal(args.study/'text.db')
    target = args.output/(args.name+'.jsonl')
    if target.exists() or target.with_suffix('.json').exists():
        raise FileExistsError(target)
    split = 'calibration' if args.action == 'calibrate' else 'validation'
    selected = [r for r in panel if r['split'] == split]
    random.Random(args.order_seed).shuffle(selected)
    calibration = None
    if args.action == 'validate':
        calibration = json.loads((args.output/'calibration.json').read_text())
        if (calibration['split'] != 'calibration' or calibration['queries'] != 16
                or calibration['reference_sha256'] != digest(args.output/'reference.json')
                or calibration['native_sha256'] != digest(args.native_library)
                or calibration['cascade_sha256'] != digest(args.cascade_library)):
            raise ValueError('Validation needs this exact calibration/library snapshot')
        selection = calibration['selection'][args.setting]
        if selection is None:
            raise ValueError('No asymmetric configuration met the calibration target')
        windows = [selection['lexical_window']]
        budgets = [selection['probes']]
        pool, rerank = selection.get('pool', calibration['pool']), selection.get('rerank', calibration['rerank'])
    else:
        windows = args.lexical_windows
        if WINDOW not in windows or len(set(windows)) != len(windows) or any(v not in (20, 50, 100) for v in windows):
            raise ValueError('Calibration requires100/100and optional50/100,20/100windows')
        budgets = args.probes
        pool, rerank = args.pool, args.rerank
        if (not budgets or len(set(budgets)) != len(budgets)
                or any(not 1 <= value <= 200000 for value in budgets)
                or budgets != sorted(budgets) or not WINDOW <= rerank <= 1_000_000
                or not 2*rerank <= pool <= 10_000_000):
            raise ValueError('Invalid calibration probe/pool/rerank budgets')
    initial_eviction_seconds = initial_eviction(args.study)
    opening = time.perf_counter()
    index = ObservedText(args.study/'text.db', cache_bytes=CACHE_BYTES, readers=4,
                         native_library=args.native_library)
    text_open_seconds = time.perf_counter()-opening
    cascade = None
    descriptor = None
    rows, attempts = [], []
    try:
        text_stats = verified_text(index, preparation)
        start = time.perf_counter()
        cascade = ObservedCascade(args.cascade_library, args.study/'cascade256-subset',
            args.study/'base.f16bin', expected_text_generation=preparation['text_generation'],
            expected_documents=preparation['documents'], probes=budgets[0], pool=pool, rerank=rerank)
        cascade_open_seconds = time.perf_counter()-start
        descriptors = direct_descriptors(args.study)
        after_open = check_resources()
        start = time.perf_counter()
        # Initialize every lexical reader's tokenizer/arithmetic once using an
        # absent literal. No held-out query or vector is used for warmup.
        for _ in range(index.readers):
            index.search('fissionhybridwarmupabsentzzzzzz', backend='block-max-wand-native')
        warmup_seconds = time.perf_counter()-start
        after_warmup = check_resources()
        descriptor = os.open(args.study/'text.db', os.O_RDONLY)
        with target.open('x') as stream:
            for lexical_window in windows:
                for probes in budgets:
                    cascade.probes = probes
                    group = []
                    for query in selected:
                        row = measured(index, cascade, query, reference[query['id']], args.regime, descriptor, lexical_window)
                        row['ordinal'] = len(rows)
                        stream.write(json.dumps(row, allow_nan=False)+'\n')
                        stream.flush()
                        rows.append(row)
                        group.append(row)
                        save(args.output/('progress-'+args.name+'.json'), dict(state='running', split=split,
                            done=len(rows), query=query['id'], probes=probes, lexical_window=lexical_window,
                            ms=row['ms'], rrf_recall_at_10=row['rrf_recall_at_10']))
                        if not row['lexical_exact'] or not row['fusion_exact']:
                            raise RuntimeError('Native lexical ranking or public RRF disagrees with its exact oracle')
                    summary = aggregate(group)
                    attempts.append(dict(probes=probes, lexical_window=lexical_window, pool=pool, rerank=rerank, **summary))
                    if args.action == 'calibrate' and not args.all_probes and summary['rrf_recall_at_10']['mean'] >= TARGET:
                        break
        after_query = check_resources()
        if verified_text(index, preparation) != text_stats:
            raise RuntimeError('Text snapshot changed during hybrid retrieval')
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if cascade is not None:
            cascade.close()
        index.close()
    unchanged(source)
    no_wal(args.study/'text.db')
    result = aggregate(rows)
    selection = choose_calibration(attempts) if args.action == 'calibrate' else calibration['selection']
    chosen = selection['baseline'] if args.action == 'calibrate' else selection[args.setting]
    report = dict(split=split, queries=len(selected), selected_probes=chosen['probes'],
        lexical_window=chosen['lexical_window'], selection=selection,
        calibration_target=TARGET, calibration_target_met=chosen['calibration_target_met'],
        calibration_sha256=digest(args.output/'calibration.json') if calibration else None,
        reference_sha256=digest(args.output/'reference.json'), source=source, source_unchanged=True,
        native_sha256=digest(args.native_library), cascade_sha256=digest(args.cascade_library),
        configuration={k: str(v) if isinstance(v, Path) else v for k, v in vars(args).items()},
        rank_window=WINDOW, rank_constant=RRF_CONSTANT, top_k=TOP_K, pool=pool, rerank=rerank,
        attempts=attempts, result=result, text_stats=text_stats,
        text_open_seconds=text_open_seconds, cascade_open_seconds=cascade_open_seconds,
        initial_eviction_seconds=initial_eviction_seconds,
        lexical_warmup_seconds=warmup_seconds, before_open=before_open, after_open=after_open,
        after_warmup=after_warmup, after_query=after_query, after_close=check_resources(),
        affinity=sorted(os.sched_getaffinity(0)), direct_descriptors=descriptors,
        queries_with_positive_qrels_in_subset=sum(any(v > 0 for v in r['present_qrels'].values()) for r in selected),
        notes=['Wall time is one public hybrid_search call, including lexical search, dense search and RRF.',
               'Observing wrappers retain return references only; arrays are copied/validated after timing.',
               'Opening and absent-token lexical setup are separate; the first dense search remains measured.',
               'Private-file cache is initially evicted before opening every run so prior cgroup ownership does not hide cache memory.',
               'Retained caches are not deliberately evicted; the whole 2.7GB text database cannot fit this 1GB cgroup.',
               'Evicted means SQLite shrink_memory and DONTNEED on the private text file, outside timing; device caches remain.',
               'Vector base, prefix and suffix use read-only O_DIRECT; a single shared IO ring is searched serially.',
               'No validation query selects probes. Failure to reach calibration target stays explicit.',
               'The32MiBSQLite budget is shared across4readers plus1writer, not32MiBperconnection.',
               'The reference remains100lexical/100dense even for an asymmetric alternative.',
               'If probes differ, performance compares whole configurations, not the lexical window alone.',
               'Topology is inherited from 113M/200k cells, not a fresh 1M build.',
               'Only five of the full 80-query panel have a positive qrel in the subset; no general RAG relevance claim.'])
    exclusive(target.with_suffix('.json'), report)
    save(args.output/('progress-'+args.name+'.json'), dict(state='complete', selected_probes=report['selected_probes'], result=result))
    print(json.dumps(dict(name=args.name, probes=report['selected_probes'], result=result)), flush=True)


def summarize(directory, names):
    directory = Path(directory)
    calibration = json.loads((directory/'calibration.json').read_text())
    failures, rows, reports, repeated = [], [], {}, {}
    common = None
    for name in names:
        report = json.loads((directory/(name+'.json')).read_text())
        reports[name] = report
        key = (report['source'], report['native_sha256'], report['cascade_sha256'], report['reference_sha256'])
        if common is None:
            common = key
        if key != common or not report['source_unchanged']:
            failures.append(name+': frozen inputs disagree')
        selection = calibration['selection'][report['configuration']['setting']]
        if (report['split'] != 'validation' or report['queries'] != 64 or selection is None
                or report['selected_probes'] != selection['probes']
                or report['lexical_window'] != selection['lexical_window']):
            failures.append(name+': validation panel or fixed budget changed')
        if report['affinity'] != [17]:
            failures.append(name+': wrong CPU affinity')
        data = [json.loads(line) for line in (directory/(name+'.jsonl')).read_text().splitlines()]
        if len(data) != 64 or len({r['query_id'] for r in data}) != 64:
            failures.append(name+': incomplete/duplicate validation measurements')
        for row in data:
            memory = row['resources']
            events = dict(line.split() for line in memory['memory.events'].splitlines())
            if (not 990_000_000 <= int(memory['memory.max']) <= MEMORY_LIMIT
                    or memory['memory.swap.max'] != '0' or int(events['oom']) or int(events['oom_kill'])):
                failures.append(name+': memory/swap/OOM guard failed')
            if not row['lexical_exact'] or not row['fusion_exact']:
                failures.append(name+': exact ranking/fusion check failed')
            setting = report['configuration']['setting']
            old = repeated.setdefault((setting, row['query_id']), row)
            if any(old[stage] != row[stage] for stage in ('lexical', 'dense', 'rrf')):
                failures.append(name+': returned rankings/scores changed across repetitions')
            rows.append(dict(row, run=name, setting=setting))
    groups = {}
    for row in rows:
        groups.setdefault((row['regime'], row['setting']), []).append(row)
    for (regime, setting), group in groups.items():
        if len(group) < 128:
            failures.append(regime+'/'+setting+': fewer than two full validation repetitions')
    return dict(verified=not failures, failures=failures,
        calibration=dict(selection=calibration['selection'], target=TARGET,
            target_met=calibration['calibration_target_met'], attempts=calibration['attempts']),
        validation={regime+'/'+setting: aggregate(group) for (regime, setting), group in groups.items()},
        runs={name: dict(text_open_seconds=r['text_open_seconds'], cascade_open_seconds=r['cascade_open_seconds'],
                        lexical_warmup_seconds=r['lexical_warmup_seconds'], after_close=r['after_close'])
              for name, r in reports.items()},
        calibration_queries=16, validation_queries=64, rank_window=WINDOW, rank_constant=RRF_CONSTANT,
        pool=calibration['pool'], rerank=calibration['rerank'], text_cache_budget_bytes=CACHE_BYTES, cpu=17, total_memory_limit=MEMORY_LIMIT,
        qrel_note='Only5/80queries have positive judgments present; RRF exact-ranking agreement is not general semantic quality.',
        topology_note='This1Msubset retains the200k-cell topology of its113Msource.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    for action in ('reference', 'calibrate', 'validate'):
        command = sub.add_parser(action)
        command.add_argument('--study', type=Path, required=True)
        command.add_argument('--output', type=Path, required=True)
        command.add_argument('--cpu', type=int, default=17)
        if action == 'reference':
            command.add_argument('--lexical-truth', type=Path)
        else:
            command.add_argument('--native-library', type=Path, required=True)
            command.add_argument('--cascade-library', type=Path, required=True)
            command.add_argument('--name', default='calibration' if action == 'calibrate' else 'validation')
            command.add_argument('--regime', choices=('retained', 'evicted'), default='retained')
            command.add_argument('--order-seed', type=int, default=221126)
            if action == 'calibrate':
                command.add_argument('--lexical-windows', type=int, nargs='+', default=[100, 50, 20])
                command.add_argument('--probes', type=int, nargs='+', default=list(PROBES))
                command.add_argument('--pool', type=int, default=POOL)
                command.add_argument('--rerank', type=int, default=RERANK)
                command.add_argument('--all-probes', action='store_true', help='Measure every declared calibration probe budget')
            else:
                command.add_argument('--setting', choices=('baseline', 'alternative'), required=True)
    command = sub.add_parser('summary')
    command.add_argument('--output', type=Path, required=True)
    command.add_argument('--names', nargs='+', required=True)
    args = parser.parse_args()
    if args.action == 'summary':
        exclusive(args.output/'summary.json', summarize(args.output, args.names))
    else:
        args.study, args.output = args.study.resolve(), args.output.resolve()
        if not args.output.is_dir():
            parser.error('An exclusive controller output directory must exist')
        if args.action != 'reference':
            args.native_library = args.native_library.resolve()
            args.cascade_library = args.cascade_library.resolve()
            if Path(args.name).name != args.name:
                parser.error('Run name must be a plain filename')
        try:
            (make_reference if args.action == 'reference' else run)(args)
        except BaseException as error:
            save(args.output/('failure-'+getattr(args, 'name', args.action)+'.json'),
                 dict(error=type(error).__name__+': '+str(error), resources=resources()))
            raise


if __name__ == '__main__':
    main()
