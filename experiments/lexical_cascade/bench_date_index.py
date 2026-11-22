#!/usr/bin/env python3
"""Replay the same indexed clone with/without its ordered-range access path.

Both modes use exactly the same source, native library and database file.
Baseline forces INDEXED BY sqlite_autoindex_ordered_values_1 only on ordered eligibility enumeration; candidate
uses the unchanged public API and must select the covering range index.
"""
import argparse
import json
import os
from pathlib import Path
import random
import re
import sys
import time

import bench_filtered as F
import measure_filtered as M

B = F.B



def force_ordered_scan(streams):
    result=[]
    for sql in streams:
        if 'FROM ordered_values AS ov WHERE ' in sql:
            sql=sql.replace('FROM ordered_values AS ov WHERE ',
                            'FROM ordered_values AS ov INDEXED BY sqlite_autoindex_ordered_values_1 WHERE ')
        elif 'ordered_values' in sql:
            raise ValueError('Unexpected ordered stream shape; refusing an unverified scan control')
        result.append(sql)
    return result


class ScanOrderedText(F.TimedText):
    def _where_plan(self, where):
        suffix,params,streams=super()._where_plan(where)
        return suffix,params,force_ordered_scan(streams)


def explain_plans(text, where, variant):
    suffix,params,streams=text._where_plan(where)
    evidence=[]
    with text._lease() as connection:
        index=connection.execute("SELECT sql FROM sqlite_schema WHERE type='index' AND name='ordered_values_by_range'").fetchone()
        if not index:raise ValueError('Private clone has no ordered_values_by_range index')
        primary=[row[1] for row in connection.execute("PRAGMA index_list('ordered_values')") if row[3]=='pk']
        if primary!=['sqlite_autoindex_ordered_values_1']:
            raise ValueError('Unexpected ordered primary B-tree name')
        columns=[row[2] for row in connection.execute("PRAGMA index_info('ordered_values_by_range')")]
        if columns!=['field','key','doc_id']:raise ValueError('Unexpected ordered range index columns')
        for sql in streams:
            slots=[int(value) for value in re.findall(r'\?(\d+)',sql)]
            if '?' in sql and not slots:raise ValueError('Expected explicitly numbered native stream parameters')
            # SQLite's Python bridge deprecates sequences with numbered gaps.
            # Only placeholder names change for EXPLAIN; bound scalar values,
            # SQL predicates and index hints are identical to the native SQL.
            explain_sql=re.sub(r'\?(\d+)','?',sql)
            bound=[params[slot-1] for slot in slots]
            rows=list(connection.execute('EXPLAIN QUERY PLAN '+explain_sql,bound))
            details=[row[3] for row in rows]
            if 'ordered_values' in sql:
                if variant=='baseline':
                    if not any('SCAN ov' in detail for detail in details) or any('ordered_values_by_range' in detail for detail in details):
                        raise ValueError('Baseline did not retain the ordered column scan')
                elif not any('SEARCH ov USING COVERING INDEX ordered_values_by_range' in detail for detail in details):
                    raise ValueError('Candidate did not use the covering ordered range index')
            evidence.append(dict(sql=sql,explain_sql=explain_sql,parameters=[{'blob_hex':v.hex()} if isinstance(v,bytes) else v for v in bound],
                                 plan=rows,index_columns=columns,primary_index=primary[0]))
    return evidence


def initial_eviction(study, prep, database):
    paths=[database]+[study/name for name in ('base.f16bin','cascade256-subset/meta.bin',
                                            'cascade256-subset/prefix.bin','cascade256-subset/suffix.bin')]
    paths += [Path(value[key]) for value in prep['columns'].values()
              for key in ('native_path','raw_values','raw_validity') if value.get(key)]
    if prep.get('pages'):paths.append(Path(prep['pages']))
    start=time.perf_counter()
    for path in paths:
        fd=os.open(path,os.O_RDONLY)
        try:os.posix_fadvise(fd,0,0,os.POSIX_FADV_DONTNEED)
        finally:os.close(fd)
    return time.perf_counter()-start


def checked_plan(path, name):
    plan = json.loads(Path(path).read_text())
    if plan.get('kind') != 'Ordered-range index access-path A/B' or plan.get('retune') is not False:
        raise ValueError('Expected a frozen ordered-index A/B plan')
    entries = [entry for entry in plan['schedule'] if entry['name'] == name]
    if len(entries) != 1:
        raise ValueError('Pass must occur exactly once in the frozen schedule')
    item = entries[0]
    study = Path(plan['study'])
    config_path = Path(plan['original_configuration'])
    if B.digest(config_path) != plan['original_configuration_sha256']:
        raise ValueError('Original calibrated budgets changed')
    original = json.loads(config_path.read_text())
    selected = original['selections'][item['case']]
    baseline = plan['variants']['baseline']
    # Validate the historical selection against its original binary and evidence,
    # not by pretending that a new candidate was used during old calibration.
    F.checked_configuration(config_path, item['case'], selected['probes'],
        Path(plan['historical_native_library']), Path(plan['cascade_library']), study=study)
    expected = dict(probes=selected['probes'], pool=F.POOL, rerank=F.RERANK,
                    lexical_window=100, vector_window=100, rank_constant=60, top_k=10)
    if any(item.get(key) != value for key, value in expected.items()):
        raise ValueError('A/B pass changed its frozen retrieval budget')
    variant = plan['variants'][item['variant']]
    if Path(__file__).resolve() != Path(variant['root'])/'experiments/lexical_cascade/bench_date_index.py':
        raise ValueError('Worker must execute its frozen variant source snapshot')
    if B.digest(variant['native_library']) != variant['native_sha256']:
        raise ValueError('Frozen native binary changed')
    if B.digest(plan['cascade_library']) != plan['cascade_sha256']:
        raise ValueError('Frozen vector binary changed')
    for relative, expected_hash in variant['source_sha256'].items():
        if B.digest(Path(variant['root'])/relative) != expected_hash:
            raise ValueError('Frozen variant source changed: '+relative)
    if B.digest(plan['build_report']) != plan['build_report_sha256']:
        raise ValueError('Clone/index build provenance changed')
    return plan, item, selected, variant


def run(plan_path, name):
    plan, item, selected, variant = checked_plan(plan_path, name)
    study, output = Path(plan['study']), Path(plan['output'])
    before = B.check_resources()
    os.sched_setaffinity(0, {17})
    prep, panel, columns, oracle, source = F.load_context(study, item['case'])
    split = plan['split']
    panel = [row for row in panel if row['split'] == split]
    expected_ids = M.query_ids(json.loads((study/'panel.json').read_text()), split)
    if {row['id'] for row in panel} != set(expected_ids):
        raise ValueError('A/B panel differs from the fixed study panel')
    random.Random(221126).shuffle(panel)
    target = output/(name+'.jsonl')
    if target.exists() or target.with_suffix('.json').exists():
        raise FileExistsError(target)
    database = Path(plan['database'])
    source[str(database)] = B.identity(database)
    if source[str(database)] != plan['database_identity']:
        raise ValueError('Private indexed clone changed')
    B.no_wal(database)
    eviction = initial_eviction(study, prep, database)
    started = time.perf_counter()
    implementation = ScanOrderedText if item['variant'] == 'baseline' else F.TimedText
    text = implementation(database, cache_bytes=B.CACHE_BYTES, readers=4,
        native_library=Path(variant['native_library']), ordered_fields=prep['ordered_fields'])
    text.lexical_timeout = plan['lexical_timeout_seconds']
    text_open = time.perf_counter()-started
    cascade, descriptor, rows = None, None, []
    try:
        text_stats = B.verified_text(text, prep)
        plan_started = time.perf_counter()
        query_plans = explain_plans(text, panel[0]['where'], item['variant'])
        plan_seconds = time.perf_counter()-plan_started
        started = time.perf_counter()
        cascade = B.ObservedCascade(Path(plan['cascade_library']), study/'cascade256-subset', study/'base.f16bin',
            expected_text_generation=prep['text_generation'], expected_documents=prep['documents'],
            columns={key: (value['native_path'], value['kind']) for key, value in prep['columns'].items()},
            category_maps={key: value['category_map'] for key, value in prep['columns'].items() if value['kind'] == 'category'},
            pages=prep['pages'], probes=item['probes'], pool=F.POOL, rerank=F.RERANK)
        cascade_open = time.perf_counter()-started
        descriptors, metadata = B.direct_descriptors(study), F.metadata_info(cascade)
        after_open = B.check_resources()
        started = time.perf_counter()
        for _ in range(text.readers):
            text.search('fissionhybridwarmupabsentzzzzzz', backend='auto')
        warmup = time.perf_counter()-started
        descriptor = os.open(database, os.O_RDONLY)
        with target.open('x') as stream:
            for query in panel:
                row = F.measured(text, cascade, query, oracle[query['id']], columns, item['regime'], descriptor)
                row.update(case=item['case'], ordinal=len(rows), variant=item['variant'])
                stream.write(json.dumps(row, allow_nan=False)+'\n')
                stream.flush()
                rows.append(row)
                B.save(output/('progress-'+name+'.json'), dict(state='running', done=len(rows), total=len(panel),
                    query=query['id'], status=row['status'], ms=row['ms'], **item))
                if row['status'] == 'ok' and not all(row[key] for key in ('lexical_exact','fusion_exact','filter_exact')):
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
    result = F.aggregate(rows)
    report = dict(case=item['case'], split=split, queries=len(panel), regime=item['regime'],
        completed=result['completed'], timeouts=result['timeouts'], errors=result['errors'],
        probes=item['probes'], pool=F.POOL, rerank=F.RERANK, result=result, variant=item['variant'],
        source=source, source_unchanged=True, configuration=selected, plan=str(plan_path), plan_sha256=B.digest(plan_path),
        database_override=str(database), original_database=str(study/'text.db'),
        build_report=plan['build_report'], build_report_sha256=plan['build_report_sha256'],
        ordered_query_plans=query_plans,
        reference_sha256=B.digest(study/'truth/reference.json'), native_sha256=B.digest(variant['native_library']),
        cascade_sha256=B.digest(plan['cascade_library']), frozen_source_root=variant['root'],
        opening=dict(text_seconds=text_open, cascade_seconds=cascade_open, initial_eviction_seconds=eviction,
                     warmup_seconds=warmup, explain_seconds=plan_seconds), text_stats=text_stats, before_open=before, after_open=after_open,
        after_queries=after_queries, after_close=B.check_resources(), affinity=sorted(os.sched_getaffinity(0)),
        direct_descriptors=descriptors, metadata_columns=metadata,
        metadata_io='buffered-asynchronous', vector_io='direct',
        environment=dict(before=F.ENVIRONMENT_BEFORE, effective={key:os.environ.get(key) for key in F.ENVIRONMENT_BEFORE}),
        loaded_sources={key: str(Path(value.__file__).resolve()) for key,value in sys.modules.copy().items()
                        if getattr(value, '__file__', None) and key.startswith('fissiondb')},
        notes=['Same fixed query/predicate/GT panel and previously calibrated budgets; no retuning.',
               'Eligibility materialization is inside the timed public hybrid API call, including SQLite IO.',
               'Both variants use the SAME indexed SQLite clone, Python sources and native binary.',
               'Baseline test subclass adds INDEXED BY sqlite_autoindex_ordered_values_1 only to ordered_values eligibility streams.',
               'Candidate public API is unmodified; EXPLAIN must show covering ordered_values_by_range.',
               'SQLite3.45.1 ignores NOT INDEXED here for WITHOUT ROWID; verified PRIMARY-index hint forces SCAN.',
               'Initial eviction includes native metadata; per-query eviction affects only SQLite.',
               'Opening/eviction excluded from query latency; their memory peaks remain included.'])
    B.exclusive(target.with_suffix('.json'), report)
    M.checked_pass(report, rows, case=item['case'], split=split, probes=item['probes'],
                   regime=item['regime'], expected_ids=expected_ids)
    B.save(output/('progress-'+name+'.json'), dict(state='complete', result=result))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plan', type=Path, required=True)
    parser.add_argument('--name', required=True)
    args = parser.parse_args()
    if Path(args.name).name != args.name:
        parser.error('A plain pass name is required')
    try:
        run(args.plan.resolve(), args.name)
    except BaseException as error:
        plan = json.loads(args.plan.read_text())
        B.save(Path(plan['output'])/('failure-'+args.name+'.json'), dict(error=repr(error), resources=B.resources()))
        raise


if __name__ == '__main__':
    main()
