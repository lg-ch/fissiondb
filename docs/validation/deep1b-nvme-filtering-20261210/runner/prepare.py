#!/usr/bin/env python3
"""Prepare private NVMe banks and freeze a new comparison binding, without searching."""
import argparse
import os
from pathlib import Path
import shutil
import struct
import sys
import time

from common import (BILLION, CONTEXT_MEMORY, NPROBE, OLD_LIBRARY, OLD_SHA, ORDER, RESERVE, RERANK,
                    ROOT, RUNTIME, TARGET, TOTAL_MEMORY, USB_LAUNCH, USB_MEASURE, USB_PROOF, WORK,
                    available_bytes, baseline, durable_mkdir, header_state, helpers, identity, limits, read, require, runtime, same_stat,
                    save, sha, sources, syncdir)


def migration_files(receipt, target, admitted_tag=None):
    require(receipt['status'] == 'complete' and Path(receipt['target_root']).resolve() == target, 'Migration incomplete or target differs')
    files = {Path(row['target']).relative_to(target).as_posix(): row for row in receipt['files']}
    require(len(files) == len(receipt['files']) == len(RUNTIME) and set(files) == set(RUNTIME), 'Migration runtime file set differs')
    for relative, row in files.items():
        path = target / relative
        expected = admitted_tag if relative == 'live/base-tags.bin' and admitted_tag is not None else row['target_identity']
        require(path.is_file() and not path.is_symlink() and same_stat(path, expected, include_nlink=admitted_tag is not None and relative == 'live/base-tags.bin'), 'Migration target identity changed: ' + relative)
        require(identity(path)['device'] == receipt['target_device'] and
                all(not parent.is_symlink() for parent in path.parents if parent.is_relative_to(target)), 'Runtime file is on another mount or redirected path')
        require(row['status'] == 'complete' and row['sha256'] == row['copy_sha256'] and
                row['destination_reread_sha256'] is None and row['destination_verify_read_bytes'] == 0 and
                row['destination_reread_complete'] is False and row['source_copy_read_bytes'] == row['target_identity']['size'] and
                row['fsync_file'] is True and row['fsync_directory'] is True,
                'Migration lacks complete transit-digest/fsync receipt: ' + relative)
    return files


def unchanged_except_links(before, after, added):
    require(all(before[k] == after[k] for k in ('device', 'inode', 'size', 'mtime_ns')), 'Hardlink preparation changed file content identity')
    require(after['nlink'] == before['nlink'] + added and after['ctime_ns'] >= before['ctime_ns'], 'Unexpected hardlink transition')


def perform(target, migration, ready, output):
    target, migration, ready, output = (Path(p).absolute() for p in (target, migration, ready, output))
    require(target == TARGET and target.is_dir() and not target.is_symlink(), 'Only the authorized existing NVMe target is admitted')
    require(not output.exists() and not output.is_symlink(), 'Preparation output must be new')
    protocol = baseline(); helper = helpers(); admission = limits(helper, search=False)
    require(sha(migration) == 'a965595760b2201e1e738efe90ec55d93a3c78bd50746e627fd29b80c14ca63c', 'Approved transit-only migration receipt differs')
    prior = WORK / 'preparation-a2'
    require(output.name == 'preparation-a3' and read(prior / 'failure.json')['error'] == "ValueError('Second opening changed private journal bytes')", 'Only documented a2 preparation recovery is admitted')
    reused = read(prior / 'hardlink-transition.json')
    require(reused['added_hardlinks'] == 5 and reused['migration_receipt_unchanged'], 'Invalid prior link transition')
    unchanged_except_links(reused['before'], reused['after'], 5)
    receipt = read(migration); files = migration_files(receipt, target, reused['after'])
    require(identity(target)['device'] == receipt['target_device'] == 66306 and receipt['source_device'] == 2050, 'NVMe/USB device admission differs')
    require(available_bytes(target) >= RESERVE + 16 * 1024 * 1024, 'NVMe reserve unavailable')
    candidate = read(ready)
    require(candidate['status'] == 'ready_for_controlled_comparison' and candidate['baseline_library_sha256'] == OLD_SHA,
            'Candidate lacks comparable correctness readiness')
    require(sha(OLD_LIBRARY) == OLD_SHA and sha(candidate['library']) == candidate['library_sha256'], 'Native library SHA differs')
    for path, digest in candidate['proofs'].items():
        require(sha(ROOT / path) == digest, 'Candidate correctness/build proof changed')
    build_path = Path(candidate['library']).parent / 'build.json'
    build = read(build_path)
    require(build['status'] == 'complete' and build['library_sha256'] == candidate['library_sha256'] and
            build['baseline_library_sha256'] == OLD_SHA, 'Candidate build is not frozen against old library')
    for relative, digest in build['source_sha256'].items():
        require(sha(build_path.parent / relative) == digest, 'Candidate native source changed: ' + relative)
    usb = read(USB_PROOF / 'preparation.json')
    usb_binding = read(USB_PROOF / 'binding.json')
    header_proof = read(USB_LAUNCH / 'live-header-binding-diagnostic.json')
    expected_sources = [usb['base']] + [str(Path(usb['index']) / n) for n in ('meta.txt', 'anchors.bin', 'offs.bin', 'scale.bin')] + [
        str(Path(usb['residual']) / n) for n in ('residual.meta', 'res512.bin')] + [
        str(Path(usb['live']) / n) for n in ('base-tags.bin', 'live.log', 'ordered-fields.json')]
    for relative, source in zip(RUNTIME, expected_sources):
        row = files[relative]
        require(row['source'] == source, 'Migration changed source path: ' + relative)
        if source in usb_binding['large_identities']:
            require(same_stat(source, usb_binding['large_identities'][source]), 'Original USB payload changed')
        digest = usb_binding['small_sha256'].get(source)
        if relative == 'live/live.log':
            digest = header_proof['mismatches'][0]['after']
        if relative == 'live/base-tags.bin':
            digest = usb['metadata']['sha256']
        if digest:
            require(row['sha256'] == digest, 'Copied payload differs from historical checksum: ' + relative)
    with (target / 'base.f16bin').open('rb') as stream:
        require(struct.unpack('<II', stream.read(8)) == (1_000_000_000, 96), 'Target corpus is not1B96d')
    require((target / 'base.f16bin').stat().st_size == 192_000_000_008, 'Target corpus size differs')
    require(header_state(target / 'live')['bound'], 'Migrated template journal must already have diagnosed binding')
    banks_root = target / 'live-abba-a2'
    crud_root = target / 'crud-a2'
    require(banks_root.is_dir() and crud_root.is_dir(), 'Prior private banks missing')
    for bank in reused['banks']:
        live = Path(bank['runtime']['live'])
        require(header_state(live)['sha256'] == header_state(target / 'live')['sha256'], 'Prior private journal content differs')
        require(sha(live / 'ordered-fields.json') == sha(target / 'live/ordered-fields.json'), 'Prior private schema differs')
    before_guard = helper.reader_guard(helper.served_files(runtime(target, target / 'live')))
    durable_mkdir(output)
    initial = dict(status='preparing', started_ns=time.time_ns(), migration=str(migration), migration_sha256=sha(migration),
                   candidate_ready=str(ready), candidate_ready_sha256=sha(ready), initial_resources=admission,
                   readers_before=before_guard, tag_before=identity(target / 'live/base-tags.bin'),
                   target_identities_before={str(target / p): identity(target / p) for p in RUNTIME},
                   available_bytes_before=available_bytes(target), reserve_bytes=RESERVE)
    save(output / 'preparation-start.json', initial)
    try:
        banks = reused['banks']
        # All links precede hashing and the new binding; never revise migration receipts.
        after_links = identity(target / 'live/base-tags.bin')
        require(after_links == reused['after'], 'Tag identity changed after prior controlled link creation')
        for relative in RUNTIME:
            if relative != 'live/base-tags.bin':
                require(identity(target / relative) == initial['target_identities_before'][str(target / relative)], 'Unrelated migration target changed')
        for bank in banks:
            require(identity(Path(bank['runtime']['live']) / 'base-tags.bin') | {'path': str(target / 'live/base-tags.bin')} == after_links,
                    'Private tag bank is not the identical immutable inode')
        save(output / 'hardlink-transition.json', dict(before=reused['before'], after=after_links, reused_prior_preparation=str(prior),
             prior_transition_sha256=sha(prior / 'hardlink-transition.json'), newly_added_hardlinks=0,
             added_hardlinks=5, unchanged_fields=['device', 'inode', 'size', 'mtime_ns'], source_transfer_sha256=files['live/base-tags.bin']['sha256'],
             destination_rehashed=False, verification='Controlled hardlinks preserve dev/inode/size/mtime; transit SHA plus fsync admitted explicitly, no full payload reread',
             migration_receipt_unchanged=sha(migration) == initial['migration_sha256'], banks=banks))
        os.environ['FISSIONDB_ANCHOR_LIBRARY'] = str(OLD_LIBRARY)
        sys.path.insert(0, str(ROOT / 'scripts'))
        from fissiondb import AnchorIndex
        from fissiondb.anchors import _lib
        require(Path(_lib._name).resolve(strict=True) == OLD_LIBRARY.resolve(strict=True), 'Preparation loaded another library')
        stabilization = []
        for bank in banks:
            r = bank['runtime']; before = header_state(r['live'])
            for opening in range(2):
                with AnchorIndex(r['index'], r['base'], residual_dir=r['residual'], live_dir=r['live'],
                                 ordered_fields={'published_at': 'timestamp'}, auto_pack_bytes=0) as index:
                    require(index.count == 1_000_000_000 and index.dim == 96 and index.anchor_count == 524288 and index.deleted_count == 0,
                            'Private bank changed corpus snapshot')
                current = header_state(r['live'])
                require(current['bound'], 'Private journal not bound after native opening')
                if opening == 0:
                    after_first = current
                else:
                    require({k:v for k,v in current.items() if k != 'identity'} == {k:v for k,v in after_first.items() if k != 'identity'}, 'Second opening changed private journal content')
            stabilization.append(dict(pass_index=bank['pass_index'], before=before, after_first=after_first, after_second=current,
                                      searches_executed=0, mutations_executed=0))
        save(output / 'journal-stabilization.json', dict(status='complete', banks=stabilization, phase='offline before binding/timing'))
        crud_bank = banks.pop()
        crud_live = Path(crud_bank['runtime']['live'])
        initial_private = {}
        for path in sorted(crud_live.iterdir()):
            if path.name != 'base-tags.bin':
                require(path.is_file() and not path.is_symlink() and path.stat().st_size <= 1024 * 1024, 'Unexpected private CRUD bootstrap file')
                initial_private[path.name] = dict(sha256=sha(path), identity=identity(path))
        crud_preparation = dict(status='complete', count=1_000_000_000, dimensions=96, **crud_bank['runtime'],
                                base_identity={k: v for k, v in identity(target / 'base.f16bin').items() if k != 'nlink'},
                                metadata=dict(sha256=files['live/base-tags.bin']['sha256'], sha256_provenance='Source transfer digest; no independent destination reread',
                                              output_identity=identity(crud_live / 'base-tags.bin')),
                                private_initial_files=initial_private, shared_tags_identity=identity(crud_live / 'base-tags.bin'),
                                journal_stabilized=True, migration_receipt=str(migration), migration_sha256=sha(migration),
                                no_payload_copy=True, no_full_payload_rehash=True)
        save(output / 'crud-preparation.json', crud_preparation)
        paths = {str(p): p for bank in banks for p in helper.served_files(bank['runtime'])}
        paths[str(crud_live / 'base-tags.bin')] = crud_live / 'base-tags.bin'
        identities = {p: identity(p) for p in paths if Path(p).name != 'live.log'}
        # Tags/base/residual are covered by migration SHA and immutable identities;
        # hashing the full payloads again per measured pass would be unnecessary.
        small = {p: sha(p) for p in paths if Path(p).name not in ('base.f16bin', 'res512.bin', 'base-tags.bin')}
        binding = dict(small_sha256=small, identities=identities, migration_sha256=sha(migration),
                       tag_sha256=files['live/base-tags.bin']['sha256'], tag_sha256_provenance='Source transfer digest; no destination full reread',
                       destination_payload_rehashed=False, all_links_created_before_binding=True,
                       private_journal_binding='64-byte SHA content; native header binding may update mtime/ctime on open/close')
        save(output / 'binding.json', binding)
        # A separate, explicit NVMe preparation receipt also serves as provenance
        # for the later private CRUD copy. It makes no search/ingestion claim.
        preparation = dict(status='complete', count=1_000_000_000, dimensions=96,
                           scope='NVMe relocation and stable private overlay preparation only; no measured performance claim',
                           **banks[1]['runtime'], base_identity={k: v for k, v in identity(target / 'base.f16bin').items() if k != 'nlink'},
                           metadata=dict(sha256=files['live/base-tags.bin']['sha256'], sha256_provenance='Source transfer digest; no independent destination reread',
                                         output_identity=identity(Path(banks[1]['runtime']['live']) / 'base-tags.bin')),
                           oracle_reference=dict(path=str(USB_PROOF / 'truth.npz'), sha256=sha(USB_PROOF / 'truth.npz'),
                                                 migration_admission='Complete source transfer digest plus fsync, no independent destination reread'),
                           migration_receipt=str(migration), migration_sha256=sha(migration), binding_sha256=sha(output / 'binding.json'))
        save(output / 'preparation.json', preparation)
        evidence = [migration, ready, build_path, USB_PROOF / 'protocol.json', USB_PROOF / 'cases.json',
                    USB_PROOF / 'query-vectors.npy', USB_PROOF / 'truth.npz', USB_LAUNCH / 'audit.json',
                    USB_LAUNCH / 'live-header-binding-diagnostic.json', USB_MEASURE / 'queries.jsonl', USB_MEASURE / 'calibration.jsonl',
                    output / 'preparation-start.json', output / 'hardlink-transition.json', output / 'journal-stabilization.json',
                    output / 'binding.json', output / 'preparation.json', output / 'crud-preparation.json', WORK / 'transit-admission-amendment-a2.json']
        evidence += [prior / 'failure.json', prior / 'hardlink-transition.json', WORK / 'journal-stat-recovery-a3.json']
        evidence += [ROOT / path for path in candidate['proofs']]
        code = {str(p): sha(p) for p in sources()}
        code.update({p: digest for p, digest in protocol['source_sha256'].items()})
        code.update({str(build_path.parent / p): digest for p, digest in build['source_sha256'].items()})
        require(available_bytes(target) >= RESERVE, 'NVMe reserve violated after preparation')
        contract = dict(status='prepared', count=1_000_000_000, dimensions=96, target=str(target), order=list(ORDER), banks=banks,
                        nprobe=NPROBE, rerank=RERANK, top_k=10, warmup_positions=list(range(16)), validation_positions=list(range(64, 128)),
                        total_memory_bytes=TOTAL_MEMORY, context_memory_bytes=CONTEXT_MEMORY, cpu=5, threads=1, swap_bytes=0,
                        libraries={'old': dict(path=str(OLD_LIBRARY), sha256=OLD_SHA),
                                   'new': dict(path=candidate['library'], sha256=candidate['library_sha256'])},
                        source_sha256=code, proof_sha256={str(p): sha(p) for p in evidence},
                        calibration=False, automatic_measurement=False, metadata='Synthetic category/date/presence copied byte-for-byte from USB',
                        migration_verification='SHA over complete source transfer, expected source hashes where available, byte count and fsync. No independent destination payload reread.',
                        crud_preparation=str(output / 'crud-preparation.json'),
                        cache='Fresh cgroup, fsync+DONTNEED+mincore0 before each opening;16 fixed calibration warmups then64 retained validation queries',
                        phase_profile='New API in native nanoseconds/counters, read after served timer; absent on old library. Total_filter_ns excludes mask export/override_clear, reported separately.',
                        constraints=['Every ID/score bit/candidate count/filter cardinality equals USB baseline and other passes',
                                     'No changed query, probe, rerank or validation tuning', 'No claim of distributed or live ingestion throughput'],
                        finished_ns=time.time_ns(), available_bytes_after=available_bytes(target), reserve_bytes=RESERVE,
                        resources=limits(helper, search=False))
        save(output / 'contract.json', contract)
        return dict(status='prepared', contract=str(output / 'contract.json'), sha256=sha(output / 'contract.json'))
    except BaseException as exc:
        save(output / 'failure.json', dict(status='failed', error=repr(exc), time_ns=time.time_ns(), memory=helper.memory()))
        raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target', type=Path, default=TARGET)
    parser.add_argument('--migration', type=Path, required=True)
    parser.add_argument('--candidate-ready', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    import json
    print(json.dumps(perform(args.target, args.migration, args.candidate_ready, args.output)))
