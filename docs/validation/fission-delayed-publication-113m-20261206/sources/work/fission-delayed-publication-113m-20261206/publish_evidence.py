#!/usr/bin/env python3
"""Publish the two completed, independently audited delayed-publication trials.

Run with --check-only first. This mode never creates files and exits nonzero
while either final audit is missing. Without that option, the destination and
publication receipt must not exist; a partial failed copy is preserved. No
database, vector, binary library, live journal, bank, or base-tags is copied.
Only named evidence directories are enumerated, never a data directory.

The final journal SHA is authenticated through the exact oracle and independent
audit, then its recorded file identity is checked with stat. The multi-GB journal
is not rehashed here. Small oracle inputs (including the excluded truth NPZ and
normalizer library) are rehashed but not published. All selected copies have a
fresh SHA check before and after copying. This is a packaging gate, not another
benchmark or a substitute for the independent audits.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys

W = Path(__file__).resolve().parent
ROOT = W.parent.parent
DEST = ROOT / 'docs/validation/fission-delayed-publication-113m-20261206'
RECEIPT = W / 'publication.json'
MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_BUNDLE_BYTES = 128 * 1024 * 1024
SHA = re.compile(r'[0-9a-f]{64}\Z')
RUNS = ('pilot-a1', 'steady-a1')

COMMON = (
    'run.py', 'run_v2.py', 'reader.py', 'measure.py', 'generation.py',
    'routing.py', 'mask.py', 'native_truth.py', 'protocol_helpers.py',
    'setup.py', 'setup_v2.py', 'launch.py', 'launch_v2.py', 'launch_oracle.py', 'capture.py',
    'build_native.py', 'offline_oracle.py', 'audit_trial.py',
    'analyze_read_latency.py', 'production-limitations-review.json',
    'test_offline_oracle.py', 'test_offline_trial.py', 'test_protocol.py',
    'test_protocol_helpers.py', 'test_audit_trial.py', 'publish_evidence.py',
    'protocol.json', 'protocol_v2.json', 'host-preflight.json',
    'initial-independent-design-review.json', 'prelaunch-independent-review.json',
    'prelaunch-v2-independent-review.json', 'protocol-helper-tests.json',
    'protocol-helper-verification.json', 'offline-oracle-helper-verification.json',
    'checkpoint-v2-tests/verification.json',
    'checkpoint-v2-tests/terminal-memory-amendment.json',
    'checkpoint-v2-tests/evidence/test_sigkill_after_checkpoint_0.json',
    'checkpoint-v2-tests/evidence/test_source_checkpoint_reuses_0.json',
)
RUN_REQUIRED = (
    'config.json', 'prepared-inputs.json', 'launch.json', 'launch-result.json',
    'clock.json', 'initialization.json', 'batches.jsonl', 'queries.jsonl',
    'mutations.jsonl', 'exports.jsonl', 'intents.jsonl', 'backlog.jsonl',
    'reader-transitions.jsonl', 'warmup.jsonl', 'reader-ready.json',
    'reader-ack.json', 'reader-report.json', 'report.json', 'CURRENT.json',
    'source-identities-before.json', 'source-identities-after.json',
    'final-unit.json', 'oracle-audit.json',
    'read-latency-analysis.json',
)
RUN_OPTIONAL = (
    'capture-correction.json', 'admission.json', 'oracle-launch.json',
    'oracle-launch-result.json', 'oracle-final-unit.json',
)
NATIVE_TESTS = (
    'native-tests-summary.json', 'test_aliases_and_compaction_re0.json',
    'test_failpoints_and_tamper_are0.json', 'test_frozen_base_tags_and_larg0.json',
    'test_real_sigkill_during_publi0.json', 'test_rotating_banks_exact_crud0.json',
)
SOURCES = (
    'tests/test_deferred_generation.py', 'tests/test_deferred_generation_checkpoint.py',
    'experiments/deferred_generation/README.md',
)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def absolute(path: str | Path) -> Path:
    p = Path(path)
    return p if p.is_absolute() else ROOT / p


def json_bytes(value) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + '\n').encode()


def regular_bounded(path: Path) -> os.stat_result:
    # Reject symlinks in any component, including an alternate root or run dir.
    if path.resolve() != path:
        raise ValueError(f'noncanonical/symlink path: {path}')
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE_BYTES:
        raise ValueError(f'not a bounded regular evidence file: {path}')
    return info


class Plan:
    def __init__(self):
        self.files = {}  # destination -> (absolute source, expected SHA or None)
        self.errors = []
        self.notes = []
        self.references = {}  # verified excluded small inputs / journal identity
        self.run_gates = {}
        self.digest_cache = {}
        self.expected_hashes = {}  # bind parsed/verified bytes through final copy

    def check(self, condition, message):
        if not condition:
            self.errors.append(message)
        return bool(condition)

    def read(self, path):
        path = absolute(path)
        try:
            regular_bounded(path)
            raw = path.read_bytes()
            if len(raw) > MAX_FILE_BYTES:
                raise ValueError('JSON grew beyond evidence size bound')
            value = json.loads(raw)
            # Bind exactly the bytes interpreted by validation, not a second
            # read that might observe different status/proof contents.
            digest = hashlib.sha256(raw).hexdigest()
            self.bind(path, digest)
            self.digest_cache[path] = digest
            return value
        except (OSError, ValueError) as exc:
            self.errors.append(f'cannot read {path}: {exc}')
            return None

    def bind(self, path, digest):
        """Keep one immutable expected SHA for all present/future selections."""
        path = absolute(path)
        prior = self.expected_hashes.get(path)
        if prior is not None and prior != digest:
            raise ValueError(f'conflicting parsed/verified SHA: {path}')
        matches = [(relative, expected) for relative, (source, expected) in self.files.items()
                   if source == path]
        if any(expected is not None and expected != digest for _, expected in matches):
            raise ValueError(f'conflicting selected SHA: {path}')
        self.expected_hashes[path] = digest
        for relative, _ in matches:
            self.files[relative] = (path, digest)

    def add(self, source, destination, expected=None, required=True):
        source, destination = absolute(source), str(destination)
        rel = Path(destination)
        if rel.is_absolute() or '..' in rel.parts or not rel.parts:
            raise ValueError(f'unsafe destination: {destination}')
        if source.suffix not in {'.py', '.json', '.jsonl', '.c', '.h', '.inc', '.md'}:
            raise ValueError(f'file type outside evidence allowlist: {source}')
        if {'data', 'invalid-terminal-captures', '.ssh', '.aws'} & set(source.parts):
            raise ValueError(f'excluded payload path: {source}')
        if expected is not None and not SHA.fullmatch(expected):
            raise ValueError(f'invalid SHA for {source}')
        if not source.exists():
            if required:
                self.errors.append(f'missing required evidence: {source}')
            return
        regular_bounded(source)
        existing = self.files.get(destination)
        if existing and existing[0] != source:
            raise ValueError(f'publication path collision: {destination}')
        if existing and existing[1] and expected and existing[1] != expected:
            raise ValueError(f'conflicting expected SHA: {source}')
        bound = self.expected_hashes.get(source)
        if bound is not None and expected is not None and bound != expected:
            raise ValueError(f'conflicting bound SHA: {source}')
        self.files[destination] = (source, expected or bound or (existing[1] if existing else None))

    def digest(self, path):
        path = absolute(path)
        regular_bounded(path)
        if path not in self.digest_cache:
            self.digest_cache[path] = sha256(path)
        return self.digest_cache[path]

    def verify(self, path, expected, size=None):
        path = absolute(path)
        try:
            if not isinstance(expected, str) or not SHA.fullmatch(expected):
                raise ValueError('invalid SHA')
            info = regular_bounded(path)
            valid = self.check(self.digest(path) == expected, f'SHA mismatch: {path}')
            if size is not None:
                valid = self.check(info.st_size == size, f'size mismatch: {path}') and valid
            if valid:
                self.bind(path, expected)
        except (OSError, ValueError) as exc:
            self.errors.append(f'cannot verify {path}: {exc}')

    def selected_source(self, path):
        return absolute(path) in {item[0] for item in self.files.values()}


def validate_capture(plan, path, unit, terminal=False):
    capture = plan.read(path)
    if not capture:
        return
    prop = capture.get('properties', {})
    group = prop.get('ControlGroup', '')
    plan.check(capture.get('unit') == unit, f'capture is for another unit: {path}')
    if terminal:
        plan.check(capture.get('terminal') is True and prop.get('MainPID') == '0'
                   and prop.get('Result') == 'success' and prop.get('ExecMainStatus') == '0'
                   and prop.get('SubState') == 'exited', f'unit not successfully exited: {path}')
    if group:
        plan.check(group.endswith('/' + unit) and group != '/', f'wrong cgroup scope: {path}')
    else:
        plan.check(not capture.get('memory') and not capture.get('processes')
                   and not capture.get('cgroup_pids'), f'root-cgroup capture forbidden: {path}')
    known_pids = set(capture.get('cgroup_pids', []))
    for process in capture.get('processes', []):
        plan.check(process.get('pid') in known_pids, f'process outside captured cgroup: {path}')


def native_sources(plan, cfg):
    receipt = cfg['native_build_evidence']
    path = absolute(receipt['path'])
    if path.parent.parent != W or not re.fullmatch(r'native-a[1-9][0-9]*', path.parent.name):
        raise ValueError(f'unexpected native build: {path}')
    prefix = 'native/' + path.parent.name
    plan.add(path, prefix + '/source-verification.json', receipt['sha256'])
    evidence = plan.read(path)
    if not evidence:
        return
    plan.check(evidence.get('returncode') == 0 and evidence.get('source_unchanged_during_build') is True,
               f'native build was not successful/sealed: {path}')
    for item in evidence['files']:
        rel = Path(item['path'])
        if rel.is_absolute() or '..' in rel.parts or rel.suffix not in {'.c', '.h', '.inc'}:
            raise ValueError(f'unexpected native source: {rel}')
        plan.add(path.parent / 'source' / rel, prefix + '/source/' + str(rel), item['sha256'])
    plan.check(evidence['library_sha256'] == cfg['native_library_sha256'], 'native library SHA contract')


def add_run(plan, name, audit_name):
    run, prefix = W / 'runs' / name, 'runs/' + name
    for rel in RUN_REQUIRED:
        plan.add(run / rel, prefix + '/' + rel)
    for rel in RUN_OPTIONAL:
        plan.add(run / rel, prefix + '/' + rel, required=False)
    if not re.fullmatch(r'independent-trial-audit-a[1-9][0-9]*\.json', audit_name):
        raise ValueError('independent audit filename must identify an exclusive attempt')
    audit_path = run / audit_name
    plan.add(audit_path, prefix + '/' + audit_name)
    cfg = plan.read(run / 'config.json')
    if not cfg:
        return
    if not plan.check(cfg.get('cycles') == 4, f'expected four publication cycles: {name}'):
        return
    for generation in range(1, 6):
        for rel in (f'generations/g{generation:04d}.json', f'first-response-{generation:04d}.json'):
            plan.add(run / rel, prefix + '/' + rel)
        if cfg.get('writer_checkpoint_each_publication'):
            rel = f'writer-checkpoint-{generation:04d}.json'
            plan.add(run / rel, prefix + '/' + rel)
    if cfg.get('writer_checkpoint_each_publication'):
        plan.add(run / 'terminal-memory.json', prefix + '/terminal-memory.json')
    if name == 'pilot-a1':
        plan.add(run / 'capture-correction.json', prefix + '/capture-correction.json')
    native_sources(plan, cfg)
    for key in ('protocol_document', 'profile_evidence'):
        item = cfg[key]
        path = absolute(item['path'])
        expected = W / ('protocol_v2.json' if cfg.get('writer_checkpoint_each_publication') else 'protocol.json')
        if key == 'profile_evidence':
            expected = ROOT / 'work/fission-frozen-graph-113m-20261206/routing-choice.json'
        if path != expected:
            raise ValueError(f'unexpected {key} path: {path}')
        dest = 'sources/' + str(path.relative_to(ROOT))
        plan.add(path, dest, item['sha256'])
    casepath = Path('/home/chatelet/fission-hybrid113m-20261129/truth/cases.json')
    if absolute(cfg['cases']) != casepath:
        raise ValueError('unexpected frozen query panel path')
    plan.add(casepath, 'references/cases.json')

    launch = plan.read(run / 'launch.json')
    prepared = plan.read(run / 'prepared-inputs.json')
    if launch and prepared:
        plan.verify(run / 'config.json', launch['config_sha256'])
        plan.verify(run / 'config.json', prepared['config_sha256'])
        plan.check(prepared.get('status') == 'prepared-not-launched', f'input preparation receipt invalid: {name}')
        plan.check(prepared['inputs'] == launch['input_hashes'], f'prepared/launch input contract: {name}')
        plan.check(prepared['python_bindings'] == launch['python_bindings'], f'prepared/launch bindings contract: {name}')
        allowed_small_inputs = {absolute(cfg[k]) for k in ('native_library', 'truth', 'normalizer_library', 'cases')}
        allowed_small_inputs.update(absolute(cfg[k]['path']) for k in (
            'native_build_evidence', 'protocol_document', 'profile_evidence'))
        plan.check(set(map(absolute, launch['input_hashes'])) == allowed_small_inputs,
                   f'launch small input allowlist differs: {name}')
        for value, digest in launch['input_hashes'].items():
            path = absolute(value)
            if path not in allowed_small_inputs:
                continue
            plan.verify(path, digest)
            if not plan.selected_source(path):
                plan.references[str(path)] = {'sha256': digest, 'reason': 'launch input verified; binary/vector artifact excluded'}
        for key in ('runner_source_hashes', 'python_bindings'):
            for value, digest in launch[key].items():
                path = absolute(value)
                valid = (path.parent == W and path.name in cfg['runner_source_names']) if key.startswith('runner') else (
                    path.parent == ROOT / 'scripts/fissiondb' and path.suffix == '.py')
                if not valid:
                    raise ValueError(f'unexpected measured source: {path}')
                plan.add(path, 'sources/' + str(path.relative_to(ROOT)), digest)

    # Choose only captures referenced by the final independent audit. This does
    # not enumerate the run tree and cannot accidentally include invalid dumps.
    audit = plan.read(audit_path) if audit_path.exists() else None
    oracle = plan.read(run / 'oracle-audit.json') if (run / 'oracle-audit.json').exists() else None
    if not audit or not oracle:
        plan.run_gates[name] = 'pending final independent audit and/or oracle'
        return
    error_start = len(plan.errors)
    plan.check(audit.get('status') == 'pass' and not audit.get('failures') and not audit.get('missing'),
               f'independent audit not pass: {audit_path}')
    plan.check(absolute(audit.get('run', '')) == run, f'audit run mismatch: {name}')
    plan.check(oracle.get('status') == 'pass' and oracle.get('all_raw_ids_scores_validated') is True
               and oracle.get('all_snapshot_cardinalities_exact') is True, f'exact oracle not pass: {name}')
    plan.check(oracle.get('generations_coverage') == [1, 2, 3, 4, 5], f'oracle generation coverage: {name}')
    implementation = run / 'audit_trial.implementation.py'
    if not implementation.exists():
        implementation = W / 'audit_trial.py'
    plan.add(implementation, prefix + '/audit_trial.implementation.py', audit['auditor_sha256'])
    plan.verify(implementation, audit['auditor_sha256'])
    plan.verify(W / 'offline_oracle.py', oracle['auditor_sha256'])
    plan.verify(run / 'queries.jsonl', oracle['raw_queries_sha256'])
    plan.check(audit['summary'].get('exact_oracle_query_count') == oracle.get('total_query_count'),
               f'independent/oracle query count mismatch: {name}')

    oracle_paths = {absolute(oracle['audited_queries_path']): oracle['audited_queries_sha256'],
                    absolute(oracle['journal_audit_path']): oracle['journal_audit_sha256']}
    oracle_paths.update({absolute(p): h for p, h in oracle['oracle_files'].items()})
    oracle_dir = absolute(oracle['journal_audit_path']).parent
    if oracle_dir.parent != run or not re.fullmatch(r'oracle-a[1-9][0-9]*', oracle_dir.name):
        raise ValueError('unexpected oracle attempt directory')
    expected_names = {'audited-queries.jsonl', 'journal-audit.json'} | {
        f'g{g:04d}-oracle.json' for g in range(1, 6)}
    if {p.name for p in oracle_paths} != expected_names or any(p.parent != oracle_dir for p in oracle_paths):
        raise ValueError('unexpected exact oracle file allowlist')
    for path, digest in oracle_paths.items():
        plan.add(path, prefix + '/' + str(path.relative_to(run)), digest)
        plan.verify(path, digest)
    plan.add(oracle_dir / 'report.json', prefix + '/' + oracle_dir.name + '/report.json',
             plan.digest(run / 'oracle-audit.json'))

    # Rehash only the exact, bounded inputs declared by this oracle. Exclude
    # binaries and NPZ from the publication while retaining authenticated SHAs.
    allowed_inputs = {run / n for n in ('batches.jsonl', 'mutations.jsonl', 'config.json')}
    allowed_inputs.update(absolute(cfg[k]) for k in ('truth', 'normalizer_library', 'cases'))
    plan.check(set(map(absolute, oracle['input_hashes'])) == allowed_inputs,
               f'oracle input list mismatch: {name}')
    for value, digest in oracle['input_hashes'].items():
        path = absolute(value)
        if path not in allowed_inputs:
            continue
        plan.verify(path, digest)
        if not plan.selected_source(path):
            plan.references[str(path)] = {'sha256': digest, 'reason': 'oracle input verified; binary/vector artifact excluded'}

    journal = plan.read(absolute(oracle['journal_audit_path']))
    if journal:
        plan.check(journal.get('status') == 'pass' and journal.get('finaljournal_sha256') == oracle['finaljournal_sha256'],
                   f'final journal SHA inconsistent: {name}')
        recorded = journal['writer_file_identities']['live.log']
        path = run / 'data/writer/live.log'
        if absolute(cfg['live']) != path.parent:
            raise ValueError('unexpected writer location')
        try:
            info = path.stat()
            actual = {'bytes': info.st_size, 'device': info.st_dev, 'inode': info.st_ino,
                      'mtime_ns': info.st_mtime_ns, 'ctime_ns': info.st_ctime_ns}
            plan.check(actual == recorded, f'journal changed after exact oracle: {name}')
            plan.references[str(path)] = {'sha256': oracle['finaljournal_sha256'], 'identity': actual,
                'reason': 'excluded live journal; SHA authenticated by two audits, identity rechecked; no reread'}
        except OSError as exc:
            plan.errors.append(f'journal identity unavailable: {exc}')

    unit = launch['unit'] if launch else ''
    for value, proof in audit['proofs'].items():
        path = absolute(value)
        if path.parent == run / 'observations' and re.fullmatch(r'[0-9]{8}T[0-9]{6}\.[0-9]+Z\.json', path.name):
            validate_capture(plan, path, unit)
            plan.add(path, prefix + '/observations/' + path.name, proof['sha256'])
        if not plan.selected_source(path):
            plan.errors.append(f'independent proof outside selected allowlist: {path}')
            continue
        plan.verify(path, proof['sha256'], proof['bytes'])
    for required in ('oracle-audit.json', 'queries.jsonl', 'report.json', 'final-unit.json'):
        plan.check(str(run / required) in audit['proofs'], f'independent audit did not authenticate {name}/{required}')
    validate_capture(plan, run / 'final-unit.json', unit, terminal=True)
    diagnostic_path = run / 'read-latency-analysis.json'
    if diagnostic_path.exists():
        diagnostic = plan.read(diagnostic_path)
        if diagnostic:
            plan.check(diagnostic.get('status') == 'complete', f'incomplete latency diagnostic: {name}')
            analyzer = diagnostic['analyzer']
            plan.check(absolute(analyzer['path']) == W / 'analyze_read_latency.py', f'unexpected diagnostic analyzer: {name}')
            plan.verify(W / 'analyze_read_latency.py', analyzer['sha256'])
            for item in diagnostic['inputs']:
                path = absolute(item['path'])
                if path.is_relative_to(run) and plan.selected_source(path):
                    plan.verify(path, item['sha256'], item['bytes'])
                else:
                    plan.errors.append(f'diagnostic input outside selected evidence: {path}')
    correction = run / 'capture-correction.json'
    if correction.exists():
        document = plan.read(correction)
        for item in document['corrections'] if document else []:
            path = absolute(item['preserved_path'])
            if path.parent != run / 'invalid-terminal-captures':
                raise ValueError('capture correction points outside preserved invalid captures')
            plan.verify(path, item['sha256'])  # authenticate SHA; never select/copy dump
            plan.references[str(path)] = {'sha256': item['sha256'], 'reason': 'invalid capture excluded; correction retained'}
    plan.run_gates[name] = 'pass' if len(plan.errors) == error_start else 'failed packaging checks'


def make_plan(pilot_audit, steady_audit):
    plan = Plan()
    for rel in COMMON:
        plan.add(W / rel, 'sources/' + str((W / rel).relative_to(ROOT)))
    for rel in SOURCES:
        plan.add(ROOT / rel, 'sources/' + rel)
    native_test_dir = ROOT / 'work/fission-deferred-generation-20261206/native-test-evidence'
    for rel in NATIVE_TESTS:
        plan.add(native_test_dir / rel, 'native-tests/' + rel)
    summary = plan.read(native_test_dir / 'native-tests-summary.json')
    if summary:
        plan.check(summary.get('status') == 'pass', 'native correctness tests did not pass')
        for item in summary['test_evidence']:
            if not plan.selected_source(item['path']):
                plan.errors.append('native receipt refers to unselected evidence: ' + item['path'])
            plan.verify(item['path'], item['sha256'])
    diagnostic = plan.read(W / 'production-limitations-review.json')
    if diagnostic:
        for item in diagnostic['evidence_file_receipts']:
            path = absolute(item['path'])
            allowed = (path.parent == W and path.name in COMMON) or path.parent in {
                ROOT / 'src', ROOT / 'experiments/deferred_generation', ROOT / 'experiments/frozen_ingest_graph'}
            if not allowed:
                raise ValueError(f'production review source outside allowlist: {path}')
            plan.add(path, 'sources/' + str(path.relative_to(ROOT)), item['sha256'])
    for rel in ('checkpoint-v2-tests/verification.json', 'checkpoint-v2-tests/terminal-memory-amendment.json',
                'offline-oracle-helper-verification.json', 'protocol-helper-verification.json'):
        receipt = plan.read(W / rel)
        if receipt:
            plan.check(receipt.get('status') == 'pass', f'test receipt not pass: {rel}')
    for name, audit in zip(RUNS, (pilot_audit, steady_audit)):
        try:
            add_run(plan, name, audit)
        except (KeyError, OSError, TypeError, ValueError) as exc:
            plan.errors.append(f'{name}: {type(exc).__name__}: {exc}')
    plan.check(not DEST.exists(), f'publication destination already exists: {DEST}')
    plan.check(not RECEIPT.exists(), f'publication receipt already exists: {RECEIPT}')
    # Check size even before both audits exist, but avoid hashing a growing run.
    total = sum(source.stat().st_size for source, _ in plan.files.values())
    plan.check(total <= MAX_BUNDLE_BYTES, f'bundle exceeds {MAX_BUNDLE_BYTES} byte safety bound')
    # Expected hashes belong to sealed sources or terminal audited artifacts;
    # growing raw files from an incomplete trial have no expected SHA here.
    for source, expected in plan.files.values():
        if expected:
            plan.verify(source, expected)
    return plan


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_exclusive(path, data):
    with path.open('xb') as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    fsync_dir(path.parent)


def publish(plan):
    if plan.errors or any(plan.run_gates.get(name) != 'pass' for name in RUNS):
        raise ValueError('publication refused until all packaging gates pass')
    if DEST.exists() or RECEIPT.exists():
        raise FileExistsError('publication destination or receipt already exists')
    entries = []
    for relative, (source, expected) in sorted(plan.files.items()):
        info = regular_bounded(source)
        digest = sha256(source)  # fresh; never rely on planning cache for copying
        if expected and digest != expected:
            raise ValueError(f'source changed since audit: {source}')
        entries.append({'original_path': str(source), 'published_path': relative,
                        'bytes': info.st_size, 'sha256': digest})
    DEST.mkdir()  # exclusive; deliberately no exist_ok and no overwrite recovery
    fsync_dir(DEST.parent)
    for entry in entries:
        source, target = Path(entry['original_path']), DEST / entry['published_path']
        target.parent.mkdir(parents=True, exist_ok=True)
        with source.open('rb') as src, target.open('xb') as dst:
            shutil.copyfileobj(src, dst, length=1024 * 1024)
            dst.flush()
            os.fsync(dst.fileno())
        if target.stat().st_size != entry['bytes'] or sha256(target) != entry['sha256'] or sha256(source) != entry['sha256']:
            raise ValueError(f'copy/source changed, partial destination preserved: {source}')
        fsync_dir(target.parent)
    manifest = {'schema': 'fission-delayed-publication-selected-evidence-v1',
        'runs': list(RUNS), 'file_count': len(entries), 'total_bytes': sum(x['bytes'] for x in entries),
        'files': entries, 'excluded_authenticated_references': plan.references,
        'exclusions': ['vectors', 'databases', 'native libraries/binaries', 'live journals',
                       'native banks', 'base-tags payloads', 'invalid terminal capture payloads', 'secrets'],
        'notes': ['Copied artifacts retain original content and absolute provenance paths.',
                  'Final live journals were not reread; exact/independent audit SHA and final file identity were checked.',
                  'The receipt records a successful immutable evidence copy, not a latency or throughput acceptance decision.']}
    write_exclusive(DEST / 'manifest.json', json_bytes(manifest))
    # Flush all newly created ancestor directories before recording completion.
    for directory in sorted({p.parent for p in DEST.rglob('*')}, key=lambda p: len(p.parts), reverse=True):
        fsync_dir(directory)
    receipt = {'status': 'published', 'destination': str(DEST), 'manifest_path': str(DEST / 'manifest.json'),
        'manifest_sha256': sha256(DEST / 'manifest.json'), 'file_count': len(entries),
        'total_bytes': manifest['total_bytes'], 'publisher_sha256': sha256(Path(__file__).resolve()),
        'run_gates': plan.run_gates, 'copy_sha_verified': True, 'overwrites': False}
    write_exclusive(RECEIPT, json_bytes(receipt))
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check-only', action='store_true', help='validate and print plan, never copy or write')
    parser.add_argument('--pilot-audit', default='independent-trial-audit-a1.json')
    parser.add_argument('--steady-audit', default='independent-trial-audit-a1.json')
    parser.add_argument('--list', action='store_true', help='also print every selected source/destination')
    args = parser.parse_args(argv)
    plan = make_plan(args.pilot_audit, args.steady_audit)
    group_bytes = {}
    for relative, (source, _) in plan.files.items():
        group = '/'.join(Path(relative).parts[:2]) if relative.startswith('runs/') else Path(relative).parts[0]
        group_bytes[group] = group_bytes.get(group, 0) + source.stat().st_size
    summary = {'status': 'blocked' if plan.errors else 'ready', 'check_only': args.check_only,
               'destination': str(DEST), 'file_count_available': len(plan.files),
               'bytes_available': sum(group_bytes.values()), 'bytes_by_group': group_bytes,
               'run_gates': plan.run_gates, 'errors': plan.errors,
               'scope': 'Explicit allowlist only; incomplete trial byte counts are not estimates of final size.'}
    if args.list:
        summary['selection'] = [{'original_path': str(source), 'published_path': relative,
                                 'bytes': source.stat().st_size} for relative, (source, _) in sorted(plan.files.items())]
    if args.check_only or plan.errors:
        print(json.dumps(summary, indent=2))
        return 1 if plan.errors else 0
    print(json.dumps(publish(plan), indent=2))
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError) as exc:
        print(json.dumps({'status': 'failed', 'error': str(exc), 'partial_destination_preserved': DEST.exists()}), file=sys.stderr)
        sys.exit(1)
