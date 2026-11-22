#!/usr/bin/env python3
"""Fixed-configuration hybrid validation on equivalent private SQLite layouts.

The only A/B variable is the physical lexical payload layout. Text IDs, every
logical SQL table, vector cells, query panel, budgets and RRF remain identical.
The fresh holdout is disjoint from the unsuccessful exploratory validation.
"""
import os
os.environ.update(OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1')
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import random
import resource
import sys
import time

import bench_hybrid as B


def layout_manifest(path, original_study, *, verify_bytes=False):
    manifest = json.loads(path.read_text())
    source = (original_study/'text.db').resolve()
    preparation = json.loads((original_study/'report.json').read_text())
    if (manifest.get('proof_version') != 1 or not manifest['verified']
            or Path(manifest['source']).resolve() != source
            or manifest['source_identity'] != B.identity(source)
            or manifest['source_identity'] != preparation['output_identities'][str(source)]):
        raise ValueError('Compaction proof does not bind the aligned original text corpus')
    copies = manifest['copies']
    if set(copies) != {'control', 'compact'} or copies['control']['sha256'] != manifest['source_sha256']:
        raise ValueError('A byte-identical control copy is required')
    if verify_bytes and B.digest(source) != manifest['source_sha256']:
        raise ValueError('Original aligned text SHA256 failed')
    for name, item in copies.items():
        target = Path(item['path']).resolve()
        if target.parent != path.parent.resolve() or item['identity'] != B.identity(target):
            raise ValueError('Private layout copy changed: '+name)
        proof = {key: item[key] for key in ('state', 'payload_proof', 'other_table_proof')}
        logical = hashlib.sha256(json.dumps(proof, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        if logical != item['logical_sha256'] or logical != manifest['logical_sha256']:
            raise ValueError('Compaction logical equality proof is inconsistent')
        required = {'documents', 'metadata', 'config', 'schema', 'payload_columns', 'bmw_terms', 'bmw_tails',
                    'postings_config', 'postings_data', 'postings_docsize', 'postings_idx'}
        if not required <= set(item['other_table_proof']):
            raise ValueError('Compaction proof omits corpus, metadata, FTS, DF or mutable tail tables')
        if (item['state']['generation'] != preparation['text_generation']
                or item['state']['state']['documents'] != preparation['documents']):
            raise ValueError('Wrong text generation in layout proof')
        if verify_bytes and B.digest(target) != item['sha256']:
            raise ValueError('Private layout SHA256 failed')
        B.no_wal(target)
    if any(copies['control'][key] != copies['compact'][key]
           for key in ('state', 'payload_proof', 'other_table_proof')):
        raise ValueError('Control and compact logical contents differ')
    return manifest


def freeze_configuration(calibration_report, probes, destination):
    """Record an explicit choice, including an honestly unmet98%target."""
    calibration_report = Path(calibration_report).resolve()
    report = json.loads(calibration_report.read_text())
    if report['split'] != 'calibration' or report['queries'] != 16 or not report['source_unchanged']:
        raise ValueError('Configuration must come from a completed16-query calibration')
    matches = [row for row in report['attempts'] if row['probes'] == probes and row['lexical_window'] == 100]
    if len(matches) != 1 or not matches[0]['lexical_all_exact'] or not matches[0]['fusion_all_exact']:
        raise ValueError('One exactly verified100/100calibration attempt is required')
    attempt = matches[0]
    selected = {key: attempt[key] for key in ('pool', 'rerank', 'probes', 'lexical_window')}
    selected.update(vector_window=100, rank_constant=60, top_k=10)
    B.exclusive(destination, dict(complete=True, calibration_only=True, validation_searches=0,
        selection=selected, target=B.TARGET, target_met=attempt['rrf_recall_at_10']['mean'] >= B.TARGET,
        calibration_quality=attempt['rrf_recall_at_10']['mean'],
        calibration_report=str(calibration_report), calibration_report_sha256=B.digest(calibration_report),
        native_sha256=report['native_sha256'], cascade_sha256=report['cascade_sha256'],
        note='Explicitly frozen before the fresh holdout. An unmet98%calibration target stays visible.'))


def checked_configuration(path):
    configuration = json.loads(path.read_text())
    if not (configuration['complete'] and configuration['calibration_only']
            and configuration['validation_searches'] == 0 and configuration['selection'] is not None):
        raise ValueError('Final validation requires an explicit frozen calibration-only selection')
    report_path = Path(configuration['calibration_report'])
    if B.digest(report_path) != configuration['calibration_report_sha256']:
        raise ValueError('Source calibration report changed')
    report = json.loads(report_path.read_text())
    if report['split'] != 'calibration' or report['queries'] != 16:
        raise ValueError('Configuration is not based on the16-query calibration')
    if any(configuration[key] != report[key] for key in ('native_sha256', 'cascade_sha256')):
        raise ValueError('Configuration does not bind the calibrated native libraries')
    selected = configuration['selection']
    matches = [row for row in report['attempts']
               if all(row[key] == selected[key] for key in ('pool', 'rerank', 'probes', 'lexical_window'))]
    if (len(matches) != 1 or matches[0]['rrf_recall_at_10']['mean'] != configuration['calibration_quality']
            or configuration['target'] != B.TARGET
            or configuration['target_met'] != (configuration['calibration_quality'] >= configuration['target'])):
        raise ValueError('Frozen configuration misstates its calibration result')
    return configuration


def context(args):
    preparation, panel, dense, source = B.load_study(args.study)
    old = json.loads((args.original_study/'panel.json').read_text())['queries']
    old_validation = {row['id'] for row in old if row['split'] == 'validation'}
    old_calibration = {row['id']: row for row in old if row['split'] == 'calibration'}
    validation = [row for row in panel if row['split'] == 'validation']
    calibration = [row for row in panel if row['split'] == 'calibration']
    if (len(validation) != 64 or set(row['id'] for row in validation).intersection(old_validation)
            or set(row['id'] for row in calibration) != set(old_calibration)):
        raise ValueError('Final holdout must contain64newvalidationqueries and unchanged16calibrationIDs')
    for row in calibration:
        previous = old_calibration[row['id']]
        if row['text'] != previous['text'] or not B.np.array_equal(row['vector'], B.np.asarray(previous['emb'], 'f4')):
            raise ValueError('Calibration query text/vector changed')
    configuration = checked_configuration(args.configuration)
    selected = configuration['selection']
    if (selected['lexical_window'], selected['vector_window'], selected['rank_constant'], selected['top_k']) != (100, 100, 60, 10):
        raise ValueError('Final fixed100/100 RRF60configuration required')
    manifest = layout_manifest(args.layouts, args.original_study)
    for item in manifest['copies'].values():
        source[item['path']] = B.identity(item['path'])
    for path in (args.layouts, args.configuration, args.original_study/'panel.json'):
        source[str(path)] = B.identity(path)
    return preparation, validation, dense, selected, manifest, source


def initial_eviction(study, database):
    start = time.perf_counter()
    files = [database]+[study/name for name in ('base.f16bin', 'cascade256-subset/meta.bin',
             'cascade256-subset/prefix.bin', 'cascade256-subset/suffix.bin')]
    for path in files:
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.posix_fadvise(descriptor, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(descriptor)
    return time.perf_counter()-start


def reference(args):
    B.check_resources()
    os.sched_setaffinity(0, {17})
    preparation, panel, dense, selected, manifest, source = context(args)
    database = Path(manifest['copies']['control']['path'])
    initial_eviction(args.study, database)
    started = time.perf_counter()
    rows = []
    with B.TextIndex(database, cache_bytes=B.CACHE_BYTES, readers=4) as index:
        initial = B.verified_text(index, preparation)
        for query in panel:
            ids, scores, stats = index.search(query['text'], top_k=100, mode='any', backend='fts5')
            ids, scores = B.checked_ranking(ids, scores, preparation['documents'], 100)
            if stats['backend'] != 'sqlite-fts5-bm25':
                raise RuntimeError('Reference did not use exhaustive FTS5')
            vector = dense[query['id']]
            fused, fusion_scores = B.rrf_reference(ids, vector['ids'])
            rows.append(dict(id=query['id'], split=query['split'], text=query['text'],
                lexical=dict(ids=ids, scores=scores), dense=vector,
                rrf=dict(ids=fused, scores=fusion_scores)))
            B.save(args.output/'reference-progress.json', dict(done=len(rows), total=64))
        if B.verified_text(index, preparation) != initial:
            raise RuntimeError('Reference text generation changed')
    B.unchanged(source)
    B.no_wal(database)
    B.exclusive(args.output/'reference.json', dict(queries=rows, source=source,
        panel_sha256=B.digest(args.study/'panel.json'), dense_truth_sha256=B.digest(args.study/'dense-truth.npz'),
        configuration_sha256=B.digest(args.configuration), layouts_sha256=B.digest(args.layouts),
        configuration=selected, seconds=time.perf_counter()-started, resources=B.check_resources(),
        source_unchanged=True, note='Exact RRF60of FTS5top100and exhaustive dense top100; fresh64validationonly.'))


def measured(index, cascade, query, oracle, regime, descriptor):
    eviction = B.evict_text(index, descriptor) if regime == 'evicted' else 0.0
    index.observed = cascade.observed = None
    usage, physical = resource.getrusage(resource.RUSAGE_SELF), B.io_bytes()
    started = time.perf_counter()
    ids, scores, stats = index.hybrid_search(cascade, query['vector'], query['text'],
        top_k=10, rank_window=100, lexical_window=100, rank_constant=60)
    ms = (time.perf_counter()-started)*1000
    after = resource.getrusage(resource.RUSAGE_SELF)
    physical = B.io_bytes()-physical
    if index.observed is None or cascade.observed is None:
        raise RuntimeError('Hybrid call skipped a retrieval branch')
    li, ls, lexical_stats = index.observed
    di, ds, vector_stats = cascade.observed
    li, ls = B.checked_ranking(li, ls, cascade.documents, 100)
    di, ds = B.checked_ranking(di, ds, cascade.documents, 100)
    ids, scores = B.checked_ranking(ids, scores, cascade.documents, 10)
    if lexical_stats['backend'] not in ('block-max-wand-native', 'sqlite-fts5-bm25'):
        raise RuntimeError('Unexpected auto lexical backend')
    lexical_exact = (li, ls) == (oracle['lexical']['ids'], oracle['lexical']['scores'])
    fusion_exact = (ids, scores) == B.rrf_reference(li, di)
    return dict(query_id=query['id'], split='validation', text=query['text'], regime=regime,
        status='ok', ms=ms, stats=stats, lexical=dict(ids=li, scores=ls), dense=dict(ids=di, scores=ds),
        rrf=dict(ids=ids, scores=scores), lexical_exact=lexical_exact, fusion_exact=fusion_exact,
        dense_recall_at_10=B.recall(di[:10], oracle['dense']['ids'][:10]),
        dense_recall_at_100=B.recall(di, oracle['dense']['ids']),
        rrf_recall_at_10=B.recall(ids, oracle['rrf']['ids']),
        api_and_fusion_ms=stats['total_ms']-lexical_stats['text_ms']-vector_stats['total_ms'],
        user_cpu_ms=(after.ru_utime-usage.ru_utime)*1000,
        system_cpu_ms=(after.ru_stime-usage.ru_stime)*1000,
        physical_read_bytes=physical, eviction_ms=eviction, resources=B.check_resources())


def aggregate(rows):
    return dict(B.aggregate(rows),
        dense_recall_at_10=B.distribution(row['dense_recall_at_10'] for row in rows),
        api_and_fusion_ms=B.distribution(row['api_and_fusion_ms'] for row in rows),
        lexical_backends=dict(Counter(row['stats']['text']['backend'] for row in rows)),
        fallback_reasons=dict(Counter(str(row['stats']['text'].get('fallback_reason')) for row in rows)))


def run(args):
    before = B.check_resources()
    os.sched_setaffinity(0, {17})
    preparation, panel, _, selected, manifest, source = context(args)
    configuration = checked_configuration(args.configuration)
    if B.digest(args.native_library) != configuration['native_sha256'] or B.digest(args.cascade_library) != configuration['cascade_sha256']:
        raise ValueError('Final native libraries differ from those used for calibration')
    oracle_data = json.loads((args.output/'reference.json').read_text())
    if (oracle_data['panel_sha256'] != B.digest(args.study/'panel.json')
            or oracle_data['dense_truth_sha256'] != B.digest(args.study/'dense-truth.npz')
            or oracle_data['layouts_sha256'] != B.digest(args.layouts)):
        raise ValueError('Final oracle is not bound to this holdout/layout proof/configuration')
    if any(oracle_data['configuration'][key] != selected[key]
           for key in ('lexical_window', 'vector_window', 'rank_constant', 'top_k')):
        raise ValueError('Exact fusion reference uses a different window or fusion rule')
    oracle = {row['id']: row for row in oracle_data['queries']}
    if set(oracle) != {row['id'] for row in panel}:
        raise ValueError('Final oracle must cover exactly the64freshvalidationqueries')
    random.Random(221126).shuffle(panel)
    database = Path(manifest['copies'][args.layout]['path'])
    target = args.output/(args.name+'.jsonl')
    if target.exists() or target.with_suffix('.json').exists():
        raise FileExistsError(target)
    eviction_seconds = initial_eviction(args.study, database)
    start = time.perf_counter()
    text = B.ObservedText(database, cache_bytes=B.CACHE_BYTES, readers=4, native_library=args.native_library)
    text_open_seconds = time.perf_counter()-start
    cascade, descriptor, rows = None, None, []
    try:
        text_stats = B.verified_text(text, preparation)
        start = time.perf_counter()
        cascade = B.ObservedCascade(args.cascade_library, args.study/'cascade256-subset', args.study/'base.f16bin',
            expected_text_generation=preparation['text_generation'], expected_documents=preparation['documents'],
            probes=selected['probes'], pool=selected['pool'], rerank=selected['rerank'])
        cascade_open_seconds = time.perf_counter()-start
        descriptors = B.direct_descriptors(args.study)
        after_open = B.check_resources()
        start = time.perf_counter()
        for _ in range(text.readers):
            text.search('fissionhybridwarmupabsentzzzzzz', backend='auto')
        warmup_seconds = time.perf_counter()-start
        descriptor = os.open(database, os.O_RDONLY)
        with target.open('x') as stream:
            for query in panel:
                row = measured(text, cascade, query, oracle[query['id']], args.regime, descriptor)
                row.update(layout=args.layout, setting=args.setting, ordinal=len(rows), configuration=selected)
                stream.write(json.dumps(row, allow_nan=False)+'\n')
                stream.flush()
                rows.append(row)
                B.save(args.output/('progress-'+args.name+'.json'), dict(state='running', done=len(rows),
                    total=64, query=query['id'], ms=row['ms'], rrf_recall_at_10=row['rrf_recall_at_10']))
                if not row['lexical_exact'] or not row['fusion_exact']:
                    raise RuntimeError('Lexical ranking or fusion differs from the exact reference')
        if B.verified_text(text, preparation) != text_stats:
            raise RuntimeError('Text snapshot changed during final validation')
        after_queries = B.check_resources()
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if cascade is not None:
            cascade.close()
        text.close()
    B.unchanged(source)
    B.no_wal(database)
    B.exclusive(target.with_suffix('.json'), dict(layout=args.layout, regime=args.regime, setting=args.setting,
        configuration=selected, source=source, source_unchanged=True,
        calibration_target=configuration['target'], calibration_target_met=configuration['target_met'],
        calibration_quality=configuration['calibration_quality'],
        reference_sha256=B.digest(args.output/'reference.json'),
        native_sha256=B.digest(args.native_library), cascade_sha256=B.digest(args.cascade_library),
        text_stats=text_stats, opening=dict(text_seconds=text_open_seconds, cascade_seconds=cascade_open_seconds,
            initial_eviction_seconds=eviction_seconds, warmup_seconds=warmup_seconds),
        before_open=before, after_open=after_open, after_queries=after_queries, after_close=B.check_resources(),
        affinity=sorted(os.sched_getaffinity(0)), direct_descriptors=descriptors, result=aggregate(rows),
        positive_qrel_queries=sum(any(v > 0 for v in q['present_qrels'].values()) for q in panel),
        notes=['Fresh64holdout, no selection by query cost or relevance coverage.',
               'Public auto lexical backend is recorded; every BM25ranking must still match exactFTS5.',
               '32MiBSQLite cache is shared across4readers and1writer; initial private-file eviction precedes every run.',
               'Retained does not mean a fully warm corpus; evicted clearsSQLite and private text file before each call.',
               'Opening and warmup are excluded. Native vector files useO_DIRECT and a serial shared IO ring.',
               'Inherited200k-cell topology from113M, not a fresh1Mbuild.']))
    B.save(args.output/('progress-'+args.name+'.json'), dict(state='complete', result=aggregate(rows)))


def summarize(output, names):
    reports, groups, seen, failures = {}, {}, {}, []
    reference = {}
    for name in names:
        report = json.loads((output/(name+'.json')).read_text())
        reports[name] = report
        frozen = (report['source'], report['configuration'], report['reference_sha256'],
                  report['native_sha256'], report['cascade_sha256'])
        setting = report['setting']
        reference.setdefault(setting, frozen)
        if reference[setting] != frozen or not report['source_unchanged'] or report['affinity'] != [17]:
            failures.append(name+': fixed configuration, source or affinity disagrees')
        rows = [json.loads(line) for line in (output/(name+'.jsonl')).read_text().splitlines()]
        if len(rows) != 64 or len({row['query_id'] for row in rows}) != 64:
            failures.append(name+': missing or duplicate validation queries')
        for row in rows:
            old = seen.setdefault((setting, row['query_id']), row)
            if any(row[stage] != old[stage] for stage in ('lexical', 'dense', 'rrf')):
                failures.append(name+': IDs/scores differ across copies or repeats')
            if not row['lexical_exact'] or not row['fusion_exact']:
                failures.append(name+': exact ranking check failed')
            events = dict(line.split() for line in row['resources']['memory.events'].splitlines())
            if (row['resources']['memory.swap.max'] != '0' or int(events['oom']) or int(events['oom_kill'])
                    or not 990_000_000 <= int(row['resources']['memory.max']) <= B.MEMORY_LIMIT):
                failures.append(name+': memory bound failed')
            groups.setdefault((setting, report['regime'], report['layout']), []).append(row)
    for key, group in groups.items():
        if len(group) != 128:
            failures.append(str(key)+': requires2full64-query repetitions')
    expected = {('fast', r, l) for r in ('retained', 'evicted') for l in ('control', 'compact')}
    if 'strict' in reference:
        expected |= {('strict', r, 'compact') for r in ('retained', 'evicted')}
    if set(groups) != expected:
        failures.append('Both layouts and both cache regimes are required')
    tables = {setting+'/'+regime+'/'+layout: aggregate(rows) for (setting, regime, layout), rows in groups.items()}
    speedup = {}
    for regime in ('retained', 'evicted'):
        if 'fast/'+regime+'/control' in tables and 'fast/'+regime+'/compact' in tables:
            a, b = tables['fast/'+regime+'/control'], tables['fast/'+regime+'/compact']
            speedup[regime] = dict(median_ratio=a['latency_ms']['p50']/b['latency_ms']['p50'],
                median_reduction=1-b['latency_ms']['p50']/a['latency_ms']['p50'])
    calibration = {setting: {key: next(r for r in reports.values() if r['setting'] == setting)[key]
                            for key in ('calibration_target', 'calibration_target_met', 'calibration_quality')}
                   for setting in reference}
    return dict(verified=not failures, failures=failures, configurations={key: value[1] for key, value in reference.items()},
        calibration=calibration,
        validation=tables, layout_speedup=speedup, queries=64, searches=sum(len(rows) for rows in groups.values()),
        opening={name: report['opening'] for name, report in reports.items()},
        positive_qrel_queries=next(iter(reports.values()))['positive_qrel_queries'] if reports else None,
        note='BM25exactness and finite-windowRRFagreement are separate from judged semantic relevance. No validation tuning.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('reference', 'run'))
    parser.add_argument('--study', type=Path, required=True)
    parser.add_argument('--original-study', type=Path, required=True)
    parser.add_argument('--configuration', type=Path, required=True)
    parser.add_argument('--layouts', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--native-library', type=Path)
    parser.add_argument('--cascade-library', type=Path)
    parser.add_argument('--name')
    parser.add_argument('--layout', choices=('control', 'compact'))
    parser.add_argument('--regime', choices=('retained', 'evicted'))
    parser.add_argument('--setting', choices=('fast', 'strict'), default='fast')
    args = parser.parse_args()
    for key in ('study', 'original_study', 'configuration', 'layouts', 'output', 'native_library', 'cascade_library'):
        value = getattr(args, key)
        if value is not None:
            setattr(args, key, value.resolve())
    if args.action == 'run' and (not args.native_library or not args.cascade_library
            or not args.layout or not args.regime or not args.name or Path(args.name).name != args.name):
        parser.error('Named layout/regime run and two frozen libraries required')
    try:
        (reference if args.action == 'reference' else run)(args)
    except BaseException as error:
        B.save(args.output/('failure-'+str(args.name or args.action)+'.json'),
               dict(error=repr(error), resources=B.resources()))
        raise


if __name__ == '__main__':
    main()
