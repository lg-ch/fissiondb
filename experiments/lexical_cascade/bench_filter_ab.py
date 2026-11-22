#!/usr/bin/env python3
"""Replay a frozen filtered hybrid budget, including all eligibility preparation.

This worker runs from a separately frozen baseline or candidate source tree.
It shares the existing study, oracle, measured call and resource/IO checks; it
does not recalibrate, rebuild, copy the corpus or write its input files.
"""
import argparse
import json
import os
from pathlib import Path
import random
import sys
import time

import bench_filtered as F
import measure_filtered as M

B = F.B


def checked_plan(path, name):
    plan = json.loads(Path(path).read_text())
    if plan.get('kind') != 'Frozen filtered hybrid lossless A/B' or plan.get('retune') is not False:
        raise ValueError('Expected a frozen lossless A/B plan')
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
        Path(baseline['native_library']), Path(plan['cascade_library']), study=study)
    expected = dict(probes=selected['probes'], pool=F.POOL, rerank=F.RERANK,
                    lexical_window=100, vector_window=100, rank_constant=60, top_k=10)
    if any(item.get(key) != value for key, value in expected.items()):
        raise ValueError('A/B pass changed its frozen retrieval budget')
    variant = plan['variants'][item['variant']]
    if Path(__file__).resolve() != Path(variant['root'])/'experiments/lexical_cascade/bench_filter_ab.py':
        raise ValueError('Worker must execute its frozen variant source snapshot')
    if B.digest(variant['native_library']) != variant['native_sha256']:
        raise ValueError('Frozen native binary changed')
    if B.digest(plan['cascade_library']) != plan['cascade_sha256']:
        raise ValueError('Frozen vector binary changed')
    for relative, expected_hash in variant['source_sha256'].items():
        if B.digest(Path(variant['root'])/relative) != expected_hash:
            raise ValueError('Frozen variant source changed: '+relative)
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
    database = study/'text.db'
    B.no_wal(database)
    eviction = F.initial_eviction(study, prep)
    started = time.perf_counter()
    text = F.TimedText(database, cache_bytes=B.CACHE_BYTES, readers=4,
        native_library=Path(variant['native_library']), ordered_fields=prep['ordered_fields'])
    text.lexical_timeout = plan['lexical_timeout_seconds']
    text_open = time.perf_counter()-started
    cascade, descriptor, rows = None, None, []
    try:
        text_stats = B.verified_text(text, prep)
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
        reference_sha256=B.digest(study/'truth/reference.json'), native_sha256=B.digest(variant['native_library']),
        cascade_sha256=B.digest(plan['cascade_library']), frozen_source_root=variant['root'],
        opening=dict(text_seconds=text_open, cascade_seconds=cascade_open, initial_eviction_seconds=eviction,
                     warmup_seconds=warmup), text_stats=text_stats, before_open=before, after_open=after_open,
        after_queries=after_queries, after_close=B.check_resources(), affinity=sorted(os.sched_getaffinity(0)),
        direct_descriptors=descriptors, metadata_columns=metadata,
        metadata_io='buffered-asynchronous', vector_io='direct',
        environment=dict(before=F.ENVIRONMENT_BEFORE, effective={key:os.environ.get(key) for key in F.ENVIRONMENT_BEFORE}),
        loaded_sources={key: str(Path(value.__file__).resolve()) for key,value in sys.modules.copy().items()
                        if getattr(value, '__file__', None) and key.startswith('fissiondb')},
        notes=['Same fixed query/predicate/GT panel and previously calibrated budgets; no retuning.',
               'Eligibility materialization is inside the timed public hybrid API call, including SQLite IO.',
               'Baseline and candidate use independently frozen Python sources and native libraries.',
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
