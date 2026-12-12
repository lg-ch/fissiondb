#!/usr/bin/env python3
"""Bind existing NVMe banks once; no runtime opening, copying, linking or search."""
import argparse
import ctypes as C
import json
from pathlib import Path
import struct
import time

from common import (CACHE_BUDGET, CACHE_FIELDS, CONTEXT_MEMORY, NPROBE, OLD_LIBRARY, OLD_SHA, ORDER, PRIOR_CAMPAIGN,
                    PRIOR_PREPARATION, RESERVE, RERANK, ROOT, TARGET, TOTAL_MEMORY,
                    USB_LAUNCH, USB_MEASURE, USB_PROOF, available_bytes, baseline,
                    durable_mkdir, header_state, helpers, identity, limits, panel,
                    read, require, save, sha, sources, verify_binding)


def inspect_banks():
    previous = read(PRIOR_PREPARATION / 'contract.json')
    prior_binding = read(PRIOR_PREPARATION / 'binding.json')
    prior_audit = read(PRIOR_CAMPAIGN / 'audit.json')
    require(previous['status'] == 'prepared' and previous['order'] == list(ORDER), 'Previous contract differs')
    require(prior_audit['status'] == 'pass' and prior_audit['validation_measurements'] == 256 and
            prior_audit['cross_pass_and_usb_ids_score_bits_candidates_filters_identical'], 'Prior NVMe qualification incomplete')
    require(previous['libraries']['new'] == dict(path=str(OLD_LIBRARY), sha256=OLD_SHA), 'Baseline A is not previous optimized library')
    require(sha(OLD_LIBRARY) == OLD_SHA, 'Baseline A changed')
    for path, digest in prior_audit['proof_sha256'].items():
        require(sha(path) == digest, 'Previous audited preparation proof changed')
    # Historical identities include the existing hardlink count and ctime.
    # Never rehash anchors, vectors, residuals or base-tags to admit this reuse.
    for path, expected in prior_binding['identities'].items():
        require(identity(path) == expected, 'Existing immutable runtime identity changed: ' + path)
    for path, digest in prior_binding['small_sha256'].items():
        if Path(path).stat().st_size <= 1024 * 1024:
            require(sha(path) == digest, 'Prior small file/header changed: ' + path)
    banks = previous['banks']
    require(len(banks) == 4 and [b['pass_index'] for b in banks] == list(range(4)) and
            [b['variant'] for b in banks] == list(ORDER), 'Exactly four prior ABBA banks required')
    stabilization_path = PRIOR_PREPARATION / 'journal-stabilization.json'
    require(sha(stabilization_path) == previous['proof_sha256'][str(stabilization_path)], 'Prior journal stabilization proof changed')
    stabilization = read(stabilization_path)
    headers = []
    for i, bank in enumerate(banks):
        live = Path(bank['runtime']['live'])
        require(live == TARGET / 'live-abba-a2' / f'pass{i}-{ORDER[i]}' and live.is_dir() and
                not live.is_symlink(), 'Unexpected private bank')
        current = header_state(live)
        require(current['bound'], 'Prior bank header is not bound')
        require(current['sha256'] == prior_binding['small_sha256'][str(live / 'live.log')], 'Journal content changed')
        old_identity = stabilization['banks'][i]['after_second']['identity']
        require(all(current['identity'][k] == old_identity[k] for k in ('path','device','inode','size','nlink')),
                'Existing private journal was replaced')
        headers.append(current)
    with (TARGET / 'base.f16bin').open('rb') as stream:
        require(struct.unpack('<II', stream.read(8)) == (1_000_000_000, 96), 'Corpus is not 1B96d')
    require(available_bytes(TARGET) >= RESERVE, 'NVMe 50GB reserve unavailable')
    return previous, prior_binding, headers


def perform(candidate_library, candidate_sha256, candidate_proofs, output):
    output, candidate_library = Path(output).absolute(), Path(candidate_library).absolute()
    require(not output.exists() and output.parent.is_dir(), 'Use a new proof directory under an existing parent')
    require(candidate_library.is_file() and not candidate_library.is_symlink(), 'Candidate library must be a regular frozen file')
    require(len(candidate_sha256) == 64 and candidate_sha256 != OLD_SHA and sha(candidate_library) == candidate_sha256,
            'Candidate SHA is missing, wrong or identical to A')
    protocol = baseline(); helper = helpers(); admission = limits(helper, search=False)
    previous, prior_binding, headers = inspect_banks()
    for variant, library in (('old',OLD_LIBRARY), ('new',candidate_library)):
        native = C.CDLL(str(library))
        require(hasattr(native, 'anchor_query_experimental_filter_profile') and
                hasattr(native, 'anchor_query_experimental_frozen_filter_stats'), 'Both variants require profile and mask APIs')
        require(hasattr(native,'anchor_index_experimental_filter_cache') == (variant == 'new') and
                hasattr(native,'anchor_query_experimental_filter_cache_stats') == (variant == 'new'), 'Cache API must exist on B only')
    # This gate only inspects accessible readers; it neither opens native indexes nor changes cache state.
    paths = {str(p): p for b in previous['banks'] for p in helper.served_files(b['runtime'])}
    readers = helper.reader_guard(list(paths.values()))
    cases, _, _, _ = panel()
    unique_predicates = len({json.dumps(c['where'],sort_keys=True,separators=(',',':')) for c in cases})
    require(unique_predicates == 118, 'Original predicate diversity changed')
    durable_mkdir(output)
    save(output / 'preparation-start.json', dict(status='binding_existing_banks', resources=admission,
        readers=readers, existing_header_states=headers, available_bytes=available_bytes(TARGET),
        no_runtime_open=True, no_new_hardlinks=True, no_payload_copy=True, no_large_payload_hash=True))
    try:
        binding = dict(identities={p: identity(p) for p in paths if Path(p).name != 'live.log'},
            journal_identities={p: identity(p) for p in paths if Path(p).name == 'live.log'},
            small_sha256={p: sha(p) for p in paths if Path(p).stat().st_size <= 1024 * 1024},
            previous_binding_sha256=sha(PRIOR_PREPARATION / 'binding.json'),
            migration_sha256=prior_binding['migration_sha256'], tag_sha256=prior_binding['tag_sha256'],
            tag_sha256_provenance=prior_binding['tag_sha256_provenance'], destination_payload_rehashed=False,
            newly_added_hardlinks=0, immutable_identity_fields=['path','device','inode','size','mtime_ns','ctime_ns','nlink'],
            private_journal_binding='64-byte SHA plus path/device/inode/size/nlink; only journal mtime/ctime may change on native open/close')
        verify_binding(binding)
        save(output / 'binding.json', binding)
        evidence = [PRIOR_PREPARATION / 'contract.json', PRIOR_PREPARATION / 'binding.json', PRIOR_PREPARATION / 'journal-stabilization.json', PRIOR_CAMPAIGN / 'audit.json',
            USB_PROOF / 'protocol.json', USB_PROOF / 'cases.json', USB_PROOF / 'query-vectors.npy', USB_PROOF / 'truth.npz',
            USB_LAUNCH / 'audit.json', USB_MEASURE / 'queries.jsonl', USB_MEASURE / 'calibration.jsonl',
            output / 'preparation-start.json', output / 'binding.json'] + [Path(p).absolute() for p in candidate_proofs]
        code = {str(p): sha(p) for p in sources()}
        code.update(protocol['source_sha256'])
        contract = dict(status='prepared', count=1_000_000_000, dimensions=96, target=str(TARGET),
            order=list(ORDER), abba_labels={'A':'old','B':'new'}, banks=previous['banks'],
            baseline_description='Previous optimized native-a2; both A and B have native profile v1',
            nprobe=NPROBE, rerank=RERANK, top_k=10, warmup_positions=list(range(16)), validation_positions=list(range(64,128)),
            total_memory_bytes=TOTAL_MEMORY, context_memory_bytes=CONTEXT_MEMORY, cpu=5, threads=1, swap_bytes=0,
            filter_cache_budget_bytes={'old':0,'new':CACHE_BUDGET}, filter_cache_fields=list(CACHE_FIELDS),
            filter_cache_configuration='B only, setter before context creation, no posting preload; 1GB within unchanged total 4GB cap',
            libraries={'old':dict(path=str(OLD_LIBRARY),sha256=OLD_SHA),
                       'new':dict(path=str(candidate_library),sha256=candidate_sha256)},
            source_sha256=code, proof_sha256={str(p):sha(p) for p in evidence}, calibration=False,
            automatic_measurement=False, metadata='Unchanged synthetic category/date/presence; 118 distinct predicates in 128-case historical panel',
            cache='Fresh cgroup, fsync+DONTNEED+mincore0 before each opening; 16 fixed calibration warmups, then 64 retained validation queries; no precomputed validation filters',
            panel_distinct_predicates=unique_predicates,
            filter_novelty='First occurrence/repetition of canonical where is recorded from actual search history; not a claim that all component postings are cold',
            phase_profile='Native profile v1 on A and B; separate cache stats v1 on B, absent on A; per-query counters except budget/owned bytes; all read outside served timer',
            constraints=['Exact ID/score-bit/candidate/filter-cardinality parity across ABBA and historical reference',
                         'No query/probe/rerank changes or validation tuning', 'Existing four live-abba-a2 banks only'],
            reserve_bytes=RESERVE, available_bytes=available_bytes(TARGET), created_ns=time.time_ns(), resources=limits(helper,search=False))
        require(contract['available_bytes'] >= RESERVE, 'NVMe reserve unavailable after binding')
        verify_binding(binding)
        save(output / 'contract.json', contract)
        return dict(status='prepared',contract=str(output/'contract.json'),sha256=sha(output/'contract.json'))
    except BaseException as exc:
        save(output/'failure.json',dict(status='failed',error=repr(exc),time_ns=time.time_ns()))
        raise


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--candidate-library',type=Path,required=True)
    parser.add_argument('--candidate-sha256',required=True)
    parser.add_argument('--candidate-proof',type=Path,action='append',default=[])
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    print(json.dumps(perform(args.candidate_library,args.candidate_sha256,args.candidate_proof,args.output)))
