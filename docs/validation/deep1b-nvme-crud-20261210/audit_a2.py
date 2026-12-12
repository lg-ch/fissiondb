#!/usr/bin/env python3
"""Independent, post-close functional audit; never opens a native index."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
from prepared_overlay import tag_identity
import struct
import subprocess
import time

import numpy as np

HERE = Path(__file__).resolve().parent
PROTOCOL_SHA = 'aa754bfc41a0e4a65c0c1c6f6e3974b2df4870010d843627c4ebe2a0d2e1bdaf'
UNIT = 'fission-deep1b-nvme-crud-20261210-a2.service'
LABELS = [
    'base initially visible with original category/date',
    'integer date lower included and upper excluded beyond2^53',
    'adjacent integer microsecond stays distinct', 'updated live vector',
    'old live category/date no longer matches', 'updated live category/date matches',
    'insert retry does not undo update', 'updated base vector', 'old base metadata removed',
    'base override enters new integer-date filter', 'missing date fails exists',
    'broad reference before metadata-only replacement',
    'metadata-only replacement retains identical frozen search results',
    'broad-filter updated base vector',
    'vector override is searched live and excluded from frozen mask',
    'base metadata clearing removes original filter', 'deleted ID cannot be fetched',
    'deleted ID cannot be fetched', 'deleted original base absent from search',
    'deleted base absent from broad category/date search',
    'deleted live absent from changed filter', 'insert retry does not resurrect deleted ID',
    'bulk target remains visible after split', 'base update persisted after reopen',
    'live survivor persisted after reopen', 'deletion persisted after reopen',
    'deletion persisted after reopen', 'category/date overrides persisted',
    'tail insert persisted', 'retry after reopen does not resurrect',
]


def require(value, message):
    if not value:
        raise ValueError(message)


def read(path):
    return json.loads(Path(path).read_text())


def sha(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for data in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(data)
    return digest.hexdigest()


def identity(path):
    path = Path(path); value = path.stat()
    return dict(path=str(path), device=value.st_dev, inode=value.st_ino, size=value.st_size,
                mtime_ns=value.st_mtime_ns, ctime_ns=value.st_ctime_ns)


def resources(value):
    require(0 < value['memory.max'] <= 4_000_000_000, 'Memory cap differs')
    require(0 < value['memory.peak'] <= value['memory.max'], 'Memory peak exceeds cap')
    require(value['memory.swap.max'] == value['memory.swap.current'] == 0, 'Swap enabled/used')
    require(all(value['memory.events'].get(k) == 0 for k in ('oom', 'oom_kill', 'oom_group_kill')), 'OOM detected')
    require(0 < value['rss_peak_bytes'] <= value['memory.max'], 'Invalid RSS peak')


def metadata(doc):
    category = ((doc * 2654435761) >> 31) & 1
    days = (((doc * 11400714819323198485) & ((1 << 64) - 1)) >> 32) % 365
    return 'g' + str(category), 1704067200_000_000 + days * 86400_000_000, doc % 11 != 0


def normalized(vector):
    vector = np.asarray(vector, dtype=np.float64)
    norm = float(np.sqrt(np.sum(vector * vector)))
    require(math.isfinite(norm) and norm > 0, 'Invalid source vector')
    return vector / norm


def perform():
    protocol_path = HERE / 'protocol-a2.json'
    require(sha(protocol_path) == PROTOCOL_SHA, 'Frozen protocol changed')
    protocol = read(protocol_path); control = HERE / 'run-a2'; output = Path(protocol['output'])
    for path, digest in {**protocol['fixed_helpers'], **protocol['source_sha256']}.items():
        require(sha(path) == digest, 'Frozen source changed: ' + path)
    require(sha(protocol['candidate']) == protocol['candidate_sha256'], 'Native library changed')
    require(not (control / 'failure.json').exists() and not (output / 'failure.json').exists(), 'Attempt contains failure evidence')
    launch = read(control / 'launch.json'); admission = read(control / 'admission.json')
    result = subprocess.run(['systemctl', '--user', 'show', UNIT, '-p', 'MainPID', '-p', 'SubState',
                             '-p', 'Result', '-p', 'ExecMainStatus', '-p', 'InvocationID'],
                            capture_output=True, text=True, check=True)
    unit = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
    require(unit['MainPID'] == '0' and unit['SubState'] == 'exited' and unit['Result'] == 'success' and
            unit['ExecMainStatus'] == '0' and unit['InvocationID'] == launch['unit']['InvocationID'], 'Worker did not close successfully')
    require(launch['returncode'] == 0 and admission['status'] == 'admitted' and
            admission['protocol_sha256'] == PROTOCOL_SHA, 'Launch/admission differs')
    report = read(output / 'report.json'); contract = read(output / 'contract.json')
    preparation = read(protocol['preparation'])
    require(report['status'] == 'pass' and report['base_count'] == 1_000_000_000 and report['dimensions'] == 96, 'Wrong result/corpus')
    require(report['new_ids'] == 163 and report['deleted_ids'] == [19, 1_000_000_000] and
            report['modified_base_ids'] == [17, 23], 'Mutation counts or IDs differ')
    require(report['contract_sha256'] == sha(output / 'contract.json') and contract['source_code_sha256'] == protocol['runner_sha256'], 'Result provenance differs')
    require(report['immutable_sources_unchanged'] is True and
            report['shared_metadata_sha256_from_preparation'] == preparation['metadata']['sha256'], 'Metadata/source assertion differs')
    require(report['small_sha256'] == contract['small_sha256'], 'Artifact hash sets differ')
    require(report['shared_tags_identity'] == contract['shared_tags_identity'] == preparation['shared_tags_identity'] == tag_identity(Path(preparation['live']) / 'base-tags.bin'), 'Shared tags identity changed')
    for path, expected in contract['inputs'].items():
        require(identity(path) == expected, 'Immutable input identity changed: ' + path)
    for path, digest in contract['small_sha256'].items():
        require(sha(path) == digest, 'Immutable small artifact changed: ' + path)
    checks = report['checks']; require([item['check'] for item in checks] == LABELS, 'Check order/count differs')
    operations = [json.loads(line) for line in (output / 'operations.jsonl').read_text().splitlines()]
    require(len(operations) == report['operation_records'] and [r['sequence'] for r in operations] == list(range(len(operations))), 'Operation journal differs')
    require([r['id'] for r in operations if r['operation'] == 'insert'] == [1_000_000_000, 1_000_000_001], 'Inserted IDs differ')
    bulk = [r for r in operations if r['operation'] == 'insert_bulk']
    require(len(bulk) == 1 and bulk[0]['first'] == 1_000_000_002 and bulk[0]['count'] == 160, 'Bulk IDs/count differ')
    require([r['id'] for r in operations if r['operation'] == 'delete'] == [19, 1_000_000_000] and
            [r['id'] for r in operations if r['operation'] == 'repeat_delete'] == [19, 1_000_000_000], 'Deletion journal differs')
    require([r['id'] for r in operations if r['operation'] == 'insert_after_checkpoint'] == [1_000_000_162], 'Checkpoint tail differs')
    split = [r['stats']['fission'] for r in operations if r['operation'] == 'fission_drained']
    require(len(split) == 1 and split[0]['splits'] > 0 and split[0]['pending_cells'] == split[0]['preparing'] == 0, 'Fission not drained')
    require(operations[-1]['operation'] == 'reopen_validated', 'Missing ordinary reopen')
    before, after = report['stats_before_close'], report['stats_after_reopen']
    require(before['allocated_count'] == after['allocated_count'] == 1_000_000_163 and
            before['deleted_count'] == after['deleted_count'] == 2 and
            before['idempotency_records'] == after['idempotency_records'], 'Reopen counters differ')
    expected_ids = {0:[19], 1:[1_000_000_000], 2:[1_000_000_001], 4:[], 5:[1_000_000_000],
                    8:[], 9:[17,1_000_000_001], 10:[17], 15:[], 18:[], 20:[],
                    22:[1_000_000_002], 27:[17,1_000_000_001], 28:[1_000_000_162]}
    for pos, expected in expected_ids.items():
        require(sorted(checks[pos]['ids']) == sorted(expected), 'Targeted CRUD search differs at ' + str(pos))
    stamp = 2**53 + 12345
    require(checks[1]['where']['published_at'] == {'gte':stamp,'lt':stamp+1} and
            checks[2]['where']['published_at'] == {'gte':stamp+1,'lt':stamp+2}, 'Exact adjacent microsecond tests differ')
    for item in checks:
        if 'scores' in item:require(all(math.isfinite(v) for v in item['scores']), 'Nonfinite score')
        if 'access_rejected' in item:require(item['access_rejected'] is True, 'Deleted access not rejected')
        if 'max_abs_normalized_error' in item:require(0 <= item['max_abs_normalized_error'] < 2e-4, 'Vector update mismatch')
    require(0 <= report['max_abs_normalized_vector_error'] < 2e-4, 'Invalid vector-error aggregate')
    def signature(item):
        return (item['ids'], np.asarray(item['scores'], dtype='<f4').tobytes(), item['native']['entries'], item['native']['snapshot']['filter_cardinality'])
    require(signature(checks[11]) == signature(checks[12]), 'Metadata-only replacement altered search signature')
    base = Path(preparation['base']); base_before = identity(base); dims = report['dimensions']
    score_error = 0.; bytes_read = 0; broad_summary = []
    with base.open('rb', buffering=0) as stream:
        def vector(doc):
            nonlocal bytes_read
            stream.seek(8 + doc * dims * 2); data = stream.read(dims * 2); bytes_read += len(data)
            require(len(data) == dims * 2, 'Short vector read')
            return normalized(np.frombuffer(data, dtype='<f2'))
        for pos, target, query_doc, sign, forbidden in [(11,23,23,1,{17}), (12,23,23,1,{17}),
                                                       (14,23,29,-1,{17}), (19,19,19,1,{17,19,23})]:
            item = checks[pos]; ids, scores = item['ids'], item['scores']; profile = item['filter_profile']
            require(len(ids) == len(set(ids)) == len(scores) == 10 and scores == sorted(scores, reverse=True), 'Invalid broad top10')
            require(len(profile) == 20 and profile[0] == 1 and profile[15] > 0 and profile[19] > 0 and
                    item['native']['snapshot']['filter_cardinality'] > 4096, 'Bulk exporter not exercised')
            require(item['target_returned'] == (target in ids), 'Target visibility evidence differs')
            if pos == 14:require(23 in ids and profile[18] >= 1, 'Vector override missing from live search/mask exclusion')
            if pos == 19:require(19 not in ids, 'Deleted base returned')
            query = sign * vector(query_doc); query /= np.linalg.norm(query)
            for doc, score in zip(ids, scores):
                require(0 <= doc < 1_000_000_000 and doc not in forbidden, 'Forbidden broad hit')
                category, date, present = metadata(doc); where = item['where']
                require(present and category == where['bench_group2'] and
                        where['published_at']['gte'] <= date < where['published_at']['lt'], 'Broad predicate violation')
                current = -vector(29) if pos == 14 and doc == 23 else vector(doc)
                error = abs(float(np.dot(normalized(current), query)) - score); score_error = max(score_error, error)
                require(error <= 2e-6, 'Independent broad score mismatch')
            broad_summary.append(dict(check=item['check'], cardinality=item['native']['snapshot']['filter_cardinality'],
                                      profile=profile, ids=ids, target_returned=item['target_returned']))
    require(identity(base) == base_before, 'Source changed during independent score audit')
    memories = [contract['initial_memory'], report['memory'], read(output / 'terminal-memory.json'), read(control / 'terminal-memory.json')]
    for value in memories:resources(value)
    return dict(status='pass', scope='Private functional CRUD, Fission split and ordinary reopen; no latency/recall/throughput claim',
                protocol_sha256=PROTOCOL_SHA, runner_sha256=protocol['runner_sha256'], auditor_sha256=sha(__file__),
                count=1_000_000_000, dimensions=96, checks=30, new_ids=163, deleted_ids=report['deleted_ids'],
                operations=len(operations), splits=split[0]['splits'], ordinary_reopen=True, crash_recovery_tested=False,
                score_max_absolute_error=score_error, score_audit_read_bytes=bytes_read, broad_queries=broad_summary,
                immutable_identities_and_small_hashes_unchanged=True, source_metadata_digest_provenance=preparation['metadata']['sha256_provenance'], shared_tags_identity=report['shared_tags_identity'], destination_metadata_full_hash_repeated=False,
                rss_peak_bytes=max(v['rss_peak_bytes'] for v in memories), cgroup_peak_bytes=max(v['memory.peak'] for v in memories),
                oom=False, swap_bytes=0, unit=unit, report_sha256=sha(output / 'report.json'),
                operation_journal_sha256=sha(output / 'operations.jsonl'), created_ns=time.time_ns(),
                limitations=['Metadata SHA is the source transfer digest plus fsync; no independent destination full reread. Worker and auditor verify unchanged shared inode/size/mtime/ctime/nlink, and native reads check payload checksums.',
                             'Returned broad scores independently recomputed from40 served FP16 rows after worker closure; override23 uses its declared replacement vector.',
                             'Exact constrained tests verify functionality, not ANN recall. Ordinary reopen is not a crash-recovery or distributed test.'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    require(not args.output.exists(), 'Refusing to overwrite audit evidence')
    try:
        value = perform()
    except BaseException as exc:
        value = dict(status='failed', error=repr(exc), auditor_sha256=sha(__file__), created_ns=time.time_ns())
        with args.output.open('x') as stream:json.dump(value,stream,indent=2);stream.write('\n');stream.flush();os.fsync(stream.fileno())
        raise
    with args.output.open('x') as stream:json.dump(value,stream,indent=2);stream.write('\n');stream.flush();os.fsync(stream.fileno())
    print(json.dumps(value))
