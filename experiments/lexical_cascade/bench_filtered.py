#!/usr/bin/env python3
"""Bounded hybrid retrieval with identical metadata predicates on both branches.

This measures the public hybrid API. Exact references and metadata are prepared
offline; calibration and validation have disjoint query IDs. No production
source or immutable vector index is written by this worker.
"""
import os
ENVIRONMENT_BEFORE = {key: os.environ.get(key) for key in (
    'FISSIONDB_CATEGORY_DIRECT', 'FISSIONDB_CATEGORY_BUFFERED', 'FISSIONDB_CATEGORY_SCALAR')}
os.environ.update(OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1')
os.environ.pop('FISSIONDB_CATEGORY_DIRECT', None)
os.environ['FISSIONDB_CATEGORY_BUFFERED'] = '1'
os.environ.pop('FISSIONDB_CATEGORY_SCALAR', None)
import argparse
from collections import Counter
import ctypes as C
import json
from pathlib import Path
import random
import resource
import threading
import time

import bench_hybrid as B

POOL, RERANK, TARGET = 16000, 2000, .98
GRID = (24576, 49152, 98304, 200000)


class LexicalDeadline(TimeoutError):
    pass


class TimedText(B.ObservedText):
    lexical_timeout = 30.0

    def _search(self, *args, **kwargs):
        expired = threading.Event()
        self.deadline_expired = expired
        deadline = time.monotonic() + self.lexical_timeout

        def progress():
            if time.monotonic() >= deadline:
                expired.set()
                return 1
            return 0

        def interrupt():
            expired.set()
            for connection in self._connections:
                connection.interrupt()

        for connection in self._connections:
            connection.set_progress_handler(progress, 1000)
        timer = threading.Timer(self.lexical_timeout, interrupt)
        timer.daemon = True
        timer.start()
        try:
            try:
                result = super()._search(*args, **kwargs)
            except Exception as error:
                if expired.is_set():
                    raise LexicalDeadline('Lexical deadline exceeded') from error
                raise
            if expired.is_set():
                raise LexicalDeadline('Lexical deadline exceeded before completion')
            return result
        finally:
            timer.cancel()
            timer.join()
            for connection in self._connections:
                connection.set_progress_handler(None, 0)


def checked_configuration(path, case, probes, native, cascade, *, study):
    data = json.loads(Path(path).read_text())
    if not (data['complete'] and data['calibration_only'] and data['validation_searches'] == 0):
        raise ValueError('Validation requires a frozen calibration-only choice')
    if data['native_sha256'] != B.digest(native) or data['cascade_sha256'] != B.digest(cascade):
        raise ValueError('Validation libraries differ from calibration')
    study = Path(study).resolve()
    if Path(data['study']).resolve() != study:
        raise ValueError('Validation study differs from the frozen calibration')
    for key, relative in (('panel_sha256', 'panel.json'), ('cases_sha256', 'cases.json'),
                          ('truth_sha256', 'truth/reference.json')):
        if data[key] != B.digest(study/relative):
            raise ValueError('Validation study/reference hash differs: '+key)
    selected = data['selections'][case]
    expected = dict(probes=probes, pool=POOL, rerank=RERANK, lexical_window=100,
                    vector_window=100, rank_constant=60, top_k=10, target=TARGET)
    if any(selected.get(key) != value for key, value in expected.items()):
        raise ValueError('Frozen configuration differs from the requested search')
    report_path = Path(selected['calibration_report'])
    if B.digest(report_path) != selected['calibration_report_sha256']:
        raise ValueError('Calibration report changed')
    report = json.loads(report_path.read_text())
    result = report['result']
    quality = result['all_queries_rrf_recall_at_10']['mean']
    met = (result['completed'] == 16 and not result['timeouts'] and not result['errors']
           and quality >= TARGET)
    if (report['split'] != 'calibration' or report['queries'] != 16 or report['case'] != case
            or report['probes'] != probes or not report['source_unchanged']
            or quality != selected['calibration_quality'] or met != selected['target_met']
            or report['reference_sha256'] != data['truth_sha256']
            or any(report[key] != data[key] for key in ('native_sha256', 'cascade_sha256'))):
        raise ValueError('Frozen choice misstates its calibration evidence')
    return selected


def load_context(study, case):
    from filtered_truth import load_inputs
    prep, panel, cases, columns = load_inputs(study)
    # Query embeddings remain untouched. The truth module exposes raw panel rows.
    if isinstance(panel, dict):
        panel = panel['queries']
    if isinstance(cases, dict):
        cases = cases['cases']
    definition = next(c for c in cases if c['id'] == case)
    predicates = {row['query_id']: row for row in definition['queries']}
    if set(predicates) != {str(row['id']) for row in panel}:
        raise ValueError('Case does not cover exactly the query panel')
    reference_path = study/'truth/reference.json'
    reference = json.loads(reference_path.read_text())
    if (not reference['complete'] or not reference['verified'] or not reference['source_unchanged']
            or reference['documents'] != prep['documents']
            or reference['text_generation'] != prep['text_generation']
            or (reference['rank_window'], reference['rank_constant'], reference['top_k']) != (100, 60, 10)):
        raise ValueError('Unverified or differently configured filtered reference')
    oracle = {row['query_id']: row for row in reference['queries'] if row['case'] == case}
    if set(oracle) != set(predicates):
        raise ValueError('Incomplete filtered reference')
    for key, filename in (('preparation', 'report.json'), ('panel', 'panel.json'),
                          ('cases', 'cases.json'), ('fields', 'fields.json'),
                          ('dense_truth_npz', 'truth/dense-truth.npz'),
                          ('dense_truth_report', 'truth/dense-truth.json')):
        if reference['hashes'][key] != B.digest(study/filename):
            raise ValueError('Filtered reference hash differs: '+key)
    if reference['hashes']['database'] != prep['database']['sha256']:
        raise ValueError('Filtered reference database differs from preparation')
    B.unchanged(reference['source'])
    # Also bind the reference itself, including its previously verified dense/SQL results.
    paths = [study/name for name in ('report.json', 'panel.json', 'fields.json', 'cases.json',
             'text.db', 'base.f16bin', 'cascade256-subset/meta.bin',
             'cascade256-subset/prefix.bin', 'cascade256-subset/suffix.bin',
             'truth/reference.json', 'truth/dense-truth.json', 'truth/dense-truth.npz')]
    for field in prep['columns'].values():
        paths += [Path(field[key]) for key in ('raw_values', 'raw_validity', 'native_path') if field.get(key)]
    if prep.get('pages'):
        paths.append(Path(prep['pages']))
    source = {str(path): B.identity(path) for path in paths}
    rows = []
    for raw in panel:
        query = dict(raw)
        query['id'] = str(raw['id'])
        query['vector'] = B.np.ascontiguousarray(raw['emb'], 'f4')
        query.update(predicates[query['id']])
        truth = oracle[query['id']]
        if (truth['status'] != 'ok' or truth['where'] != query['where']
                or truth['eligible_count'] != query['eligible_count']
                or truth['eligible_ids_sha256'] != query['eligible_ids_sha256']):
            raise ValueError('Predicate/eligible corpus differs from its exact reference')
        rows.append(query)
    return prep, rows, columns, oracle, source


def initial_eviction(study, prep):
    paths = [study/name for name in ('text.db', 'base.f16bin', 'cascade256-subset/meta.bin',
                                   'cascade256-subset/prefix.bin', 'cascade256-subset/suffix.bin')]
    paths += [Path(value[key]) for value in prep['columns'].values()
              for key in ('native_path', 'raw_values', 'raw_validity') if value.get(key)]
    if prep.get('pages'):
        paths.append(Path(prep['pages']))
    start = time.perf_counter()
    for path in paths:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)
    return time.perf_counter()-start


def metadata_info(cascade):
    result = {}
    for name, (handle, kind) in cascade.fields.items():
        values = (C.c_uint64*6)()
        info = cascade.lib.sc_category_info if kind == 'category' else cascade.lib.sc_range_info
        if info(handle, values) or values[5]:
            raise RuntimeError('Metadata must retain the previously validated buffered/asynchronous path: '+name)
        result[name] = dict(documents=int(values[0]), cells=int(values[1]), kind_or_cardinality=int(values[2]),
                           disk_bytes=int(values[3]), resident_bytes=int(values[4]), direct=bool(values[5]))
    return result


def measured(index, cascade, query, oracle, columns, regime, descriptor):
    from filtered_truth import oracle_mask
    eviction = B.evict_text(index, descriptor) if regime == 'evicted' else 0.0
    index.observed = cascade.observed = None
    index.deadline_expired = None
    before, physical = resource.getrusage(resource.RUSAGE_SELF), B.io_bytes()
    start = time.perf_counter()
    row = dict(query_id=query['id'], split=query['split'], where=query['where'],
               eligible_count=query['eligible_count'], selectivity=query['selectivity'],
               regime=regime, probes=cascade.probes, lexical_deadline_ms=index.lexical_timeout*1000)
    try:
        ids, scores, stats = index.hybrid_search(cascade, query['vector'], query['text'],
            where=query['where'], top_k=10, rank_window=100, lexical_window=100, rank_constant=60)
        elapsed = (time.perf_counter()-start)*1000
        after = resource.getrusage(resource.RUSAGE_SELF)
        read_bytes = B.io_bytes()-physical
        if index.observed is None or cascade.observed is None:
            raise RuntimeError('Public hybrid API skipped a retrieval branch')
        li, ls, lexstats = index.observed
        di, ds, vectorstats = cascade.observed
        li, ls = B.checked_ranking(li, ls, cascade.documents, 100)
        di, ds = B.checked_ranking(di, ds, cascade.documents, 100)
        ids, scores = B.checked_ranking(ids, scores, cascade.documents, 10)
        if lexstats['backend'] not in ('block-max-wand-native', 'sqlite-fts5-bm25'):
            raise RuntimeError('Unexpected lexical backend')
        accepted = all(bool(oracle_mask(query['where'], columns, ids=B.np.asarray(ranking, dtype='u4')).all())
                       for ranking in (li, di, ids))
        lexical_exact = (li, ls) == (oracle['lexical']['ids'], oracle['lexical']['scores'])
        fusion_exact = (ids, scores) == B.rrf_reference(li, di)
        row.update(status='ok', ms=elapsed, stats=stats, lexical=dict(ids=li, scores=ls),
                   dense=dict(ids=di, scores=ds), rrf=dict(ids=ids, scores=scores),
                   lexical_exact=lexical_exact, fusion_exact=fusion_exact, filter_exact=accepted,
                   dense_recall_at_10=B.recall(di[:10], oracle['dense']['ids'][:10]),
                   dense_recall_at_100=B.recall(di, oracle['dense']['ids']),
                   rrf_recall_at_10=B.recall(ids, oracle['rrf']['ids']),
                   api_and_fusion_ms=stats['total_ms']-lexstats['text_ms']-vectorstats['total_ms'])
    except Exception as error:
        elapsed = (time.perf_counter()-start)*1000
        after = resource.getrusage(resource.RUSAGE_SELF)
        read_bytes = B.io_bytes()-physical
        expired = index.deadline_expired is not None and index.deadline_expired.is_set()
        row.update(status='timeout' if isinstance(error, LexicalDeadline) or expired else 'error',
                   ms=elapsed, error=type(error).__name__+': '+str(error))
    # Cleanup and independent eligibility/score checks do not count as API latency.
    for connection in index._connections:
        if connection.in_transaction:
            connection.execute('ROLLBACK')
    row.update(user_cpu_ms=(after.ru_utime-before.ru_utime)*1000,
               system_cpu_ms=(after.ru_stime-before.ru_stime)*1000,
               physical_read_bytes=read_bytes, eviction_ms=eviction, resources=B.check_resources())
    return row


def aggregate(rows):
    if not rows:
        raise ValueError('No measurements')
    ok = [row for row in rows if row['status'] == 'ok']
    censored = len(ok) != len(rows)
    result = dict(measurements=len(rows), queries=len({row['query_id'] for row in rows}),
                  completed=len(ok), timeouts=sum(row['status'] == 'timeout' for row in rows),
                  errors=sum(row['status'] == 'error' for row in rows),
                  eligible_count=B.distribution(row['eligible_count'] for row in rows),
                  selectivity=B.distribution(row['selectivity'] for row in rows),
                  all_queries_rrf_recall_at_10=B.distribution(row['rrf_recall_at_10'] if row['status'] == 'ok' else 0.0 for row in rows),
                  completed_latency_ms=B.distribution(row['ms'] for row in ok),
                  latency_ms=B.distribution([] if censored else (row['ms'] for row in ok)),
                  censored_elapsed_ms=B.distribution(row['ms'] for row in rows if row['status'] != 'ok'),
                  query_rss_max=max(row['resources']['rss_bytes'] for row in rows),
                  rss_highwater_max=max(row['resources']['maxrss_bytes'] for row in rows),
                  cgroup_peak=max(int(row['resources']['memory.peak']) for row in rows),
                  cgroup_file_cache_max=max(row['resources']['cgroup_memory_stat']['file'] for row in rows),
                  cgroup_anon_max=max(row['resources']['cgroup_memory_stat']['anon'] for row in rows))
    for key in ('dense_recall_at_10', 'dense_recall_at_100', 'rrf_recall_at_10', 'api_and_fusion_ms',
                'physical_read_bytes', 'user_cpu_ms', 'system_cpu_ms'):
        result[key] = B.distribution(row[key] for row in ok)
    for key in ('lexical_exact', 'fusion_exact', 'filter_exact'):
        result[key.replace('_exact', '_all_exact')] = bool(ok) and all(row[key] for row in ok)
    result['lexical_backends'] = dict(Counter(row['stats']['text']['backend'] for row in ok))
    result['text_ms'] = B.distribution(row['stats']['text']['text_ms'] for row in ok)
    result['vector_ms'] = B.distribution(row['stats']['vector']['total_ms'] for row in ok)
    result['dense_count'] = B.distribution(len(row['dense']['ids']) for row in ok)
    result['lexical_count'] = B.distribution(len(row['lexical']['ids']) for row in ok)
    result['cascade_read_bytes'] = B.distribution(sum(row['stats']['vector'][key] for key in
        ('stage1_bytes', 'stage2_bytes', 'rerank_bytes')) for row in ok)
    for branch in ('text', 'vector'):
        keys = set().union(*(row['stats'][branch] for row in ok)) if ok else set()
        result[branch+'_counters'] = {key: B.distribution(row['stats'][branch][key] for row in ok)
            for key in keys if all(isinstance(row['stats'][branch].get(key), (int, float)) for row in ok)}
    keys = set().union(*(row['stats']['vector']['metadata'] for row in ok)) if ok else set()
    result['metadata_counters'] = {key: B.distribution(row['stats']['vector']['metadata'][key] for row in ok) for key in keys}
    return result


def run(args):
    before = B.check_resources()
    os.sched_setaffinity(0, {17})
    prep, panel, columns, oracle, source = load_context(args.study, args.case)
    split = 'calibration' if args.action == 'calibrate' else 'validation'
    panel = [row for row in panel if row['split'] == split]
    if len(panel) != (16 if split == 'calibration' else 64):
        raise ValueError('Wrong calibration/validation panel')
    selected = None
    if args.action == 'validate':
        selected = checked_configuration(args.configuration, args.case, args.probes,
                                         args.native_library, args.cascade_library, study=args.study)
    random.Random(221126).shuffle(panel)
    target = args.output/(args.name+'.jsonl')
    if target.exists() or target.with_suffix('.json').exists():
        raise FileExistsError(target)
    database = args.study/'text.db'
    B.no_wal(database)
    eviction = initial_eviction(args.study, prep)
    started = time.perf_counter()
    text = TimedText(database, cache_bytes=B.CACHE_BYTES, readers=4,
                     native_library=args.native_library, ordered_fields=prep['ordered_fields'])
    text.lexical_timeout = args.lexical_timeout
    text_open = time.perf_counter()-started
    cascade, descriptor, rows = None, None, []
    try:
        text_stats = B.verified_text(text, prep)
        started = time.perf_counter()
        cascade = B.ObservedCascade(args.cascade_library, args.study/'cascade256-subset', args.study/'base.f16bin',
            expected_text_generation=prep['text_generation'], expected_documents=prep['documents'],
            columns={name: (item['native_path'], item['kind']) for name, item in prep['columns'].items()},
            category_maps={name: item['category_map'] for name, item in prep['columns'].items() if item['kind'] == 'category'},
            pages=prep['pages'], probes=args.probes, pool=POOL, rerank=RERANK)
        cascade_open = time.perf_counter()-started
        descriptors = B.direct_descriptors(args.study)
        metadata = metadata_info(cascade)
        after_open = B.check_resources()
        started = time.perf_counter()
        for _ in range(text.readers):
            text.search('fissionhybridwarmupabsentzzzzzz', backend='auto')
        warmup = time.perf_counter()-started
        descriptor = os.open(database, os.O_RDONLY)
        with target.open('x') as stream:
            for query in panel:
                row = measured(text, cascade, query, oracle[query['id']], columns, args.regime, descriptor)
                row.update(case=args.case, ordinal=len(rows))
                stream.write(json.dumps(row, allow_nan=False)+'\n')
                stream.flush()
                rows.append(row)
                B.save(args.output/('progress-'+args.name+'.json'), dict(state='running', case=args.case,
                    split=split, done=len(rows), total=len(panel), query=query['id'], status=row['status'], ms=row['ms']))
                if row['status'] == 'ok' and not all(row[key] for key in ('lexical_exact', 'fusion_exact', 'filter_exact')):
                    raise RuntimeError('Exact lexical, fusion or metadata correctness failed')
        if B.verified_text(text, prep) != text_stats:
            raise RuntimeError('Text snapshot changed during retrieval')
        after_queries = B.check_resources()
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if cascade is not None:
            cascade.close()
        text.close()
    B.unchanged(source)
    B.no_wal(database)
    result = aggregate(rows)
    B.exclusive(target.with_suffix('.json'), dict(case=args.case, split=split, queries=len(panel),
        completed=result['completed'], timeouts=result['timeouts'], errors=result['errors'], probes=args.probes,
        regime=args.regime, pool=POOL, rerank=RERANK, result=result,
        source=source, source_unchanged=True, configuration=selected,
        reference_sha256=B.digest(args.study/'truth/reference.json'),
        native_sha256=B.digest(args.native_library), cascade_sha256=B.digest(args.cascade_library),
        opening=dict(text_seconds=text_open, cascade_seconds=cascade_open, initial_eviction_seconds=eviction,
                     warmup_seconds=warmup), text_stats=text_stats, before_open=before, after_open=after_open,
        after_queries=after_queries, after_close=B.check_resources(), affinity=sorted(os.sched_getaffinity(0)),
        direct_descriptors=descriptors, metadata_columns=metadata,
        metadata_io='buffered-asynchronous', vector_io='direct',
        environment=dict(before=ENVIRONMENT_BEFORE, effective={key: os.environ.get(key) for key in ENVIRONMENT_BEFORE}), notes=[
            'Synthetic independent categories/dates, not actual source-document attributes.',
            'Same predicate before top100 in both branches, global corpus BM25 DF; RRF60top10.',
            '16calibration/64validation panel reused from previous unfiltered study; no validation tuning.',
            'Lexical timeout is censored, never treated as an empty successful result.',
            'Raw oracle metadata and instrumentation are included in reported memory.',
            'Retained is bounded-cache reuse, not a fully warm corpus. Evicted additionally clears lexical cache per query.',
            'Vectors/residuals use O_DIRECT; metadata retain the previously validated buffered/asynchronous path.',
            'Metadata page cache is included in the cgroup limit; only lexical caches are evicted per call in the evicted regime.',
            'Opening and eviction are excluded from search latency.']))
    B.save(args.output/('progress-'+args.name+'.json'), dict(state='complete', result=result))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('calibrate', 'validate'))
    for name in ('study', 'output', 'native-library', 'cascade-library'):
        parser.add_argument('--'+name, type=Path, required=True)
    parser.add_argument('--configuration', type=Path)
    parser.add_argument('--case', required=True)
    parser.add_argument('--name', required=True)
    parser.add_argument('--probes', type=int, choices=GRID, required=True)
    parser.add_argument('--regime', choices=('retained', 'evicted'), default='retained')
    parser.add_argument('--lexical-timeout', type=float, required=True)
    args = parser.parse_args()
    for key in ('study', 'output', 'native_library', 'cascade_library', 'configuration'):
        value = getattr(args, key)
        if value is not None:
            setattr(args, key, value.resolve())
    if (Path(args.name).name != args.name or not 0 < args.lexical_timeout <= 300
            or args.action == 'validate' and not args.configuration
            or args.action == 'calibrate' and args.regime != 'retained'):
        parser.error('Named bounded run and frozen validation configuration are required')
    try:
        run(args)
    except BaseException as error:
        B.save(args.output/('failure-'+args.name+'.json'), dict(error=repr(error), resources=B.resources()))
        raise


if __name__ == '__main__':
    main()
