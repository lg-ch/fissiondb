"""Publish a bounded, explicit evidence selection; never copy live databases."""
import hashlib
import json
from pathlib import Path
import shutil

WORK = Path(__file__).resolve().parent
ROOT = WORK.parents[1]
DESTINATION = ROOT/'docs/validation/fission-live-113m-20261205'


def main():
    required = {
        'ingestion/report.json':'complete', 'ingestion/journal-audit.json':'pass',
        'ingestion/audit.json':'pass', 'independent-measurement-review.json':'pass',
        'mutations/recovery/report.json':'complete', 'ann-crud/report.json':'pass',
        'independent-crud-review.json':'pass', 'final-source-verification.json':'pass',
    }
    for relative, status in required.items():
        assert json.loads((WORK/relative).read_text())['status'] == status, relative
    assert not DESTINATION.exists()
    chosen = set(required)
    chosen.update('''config.json host.json choice-before-validation.json
    initialization.json initialization.log initialization-a2.log
    oracle-correction-amendment.json config-before-native-oracle.json choice-dotraw-unqualified.json
    ingestion-watchdog-amendment.json ingestion-watchdog-set-property-failure.json
    runtime-extension-probe-a2.json runtime-extension-cleanup.json ingestion-concurrency-observation.json
    live-oracle.npz live-oracle-proof.json native-tests.log regression-tests.log journal-auditor-tests.log
    native/source-verification-438b5987.json
    build-a1/report.json build-a1/predicate-verification.json build-a1/service-final.json
    native-truth-a1/report.json native-truth-a1/native-truth.npz native-truth-a1/service-final.json native-truth-smoke.json
    calibration/report.json calibration-native/report.json calibration-native/queries.jsonl
    ingestion/batches.jsonl ingestion/queries.jsonl ingestion/audited-queries.jsonl
    mutations/initial.json mutations/plan.json mutations/intents.jsonl mutations/ledger.jsonl
    mutations/sentinels.jsonl mutations/queries.jsonl mutations/query-audit.jsonl
    mutations/ready.json mutations/expected-final.json mutations/receipts.json mutations/crash-controller.json
    mutations/recovery/queries.jsonl mutations/recovery/audit.jsonl
    ann-crud/queries.jsonl ann-crud/audit.jsonl
    mutation-protocol.md
    build_base_tags.py verify_base_tags.py measure.py measure-dotraw-attempt1.py ingest.py
    native_truth.py native_truth_norm.c live_oracle.py audit_ingest_journal.py
    mutations.py mutation_audit.py ann_crud.py launch.py capture_phase.py crash_after_ack.py
    verify_final_sources.py publish_evidence.py'''.split())
    for pattern in ('launch-*.json','started-*.json','final-*.json'):
        chosen.update(p.name for p in WORK.glob(pattern))
    # Small captured versions support the mutation ledger. No base, journal,
    # rows, postings, native library, private key or other large data is selected.
    chosen.update(str(p.relative_to(WORK)) for p in (WORK/'mutations/vectors').glob('*.npy'))
    chosen.update(p.name for p in WORK.glob('test_*.py'))
    selected = [(WORK/name,Path(name)) for name in sorted(chosen)]
    dependencies = json.loads((WORK/'native/source-verification-438b5987.json').read_text())
    for row in dependencies['local_compiler_dependencies']:
        path = Path(row['path']); selected.append((path,Path('source')/path.relative_to(ROOT)))
    for relative in ('scripts/fissiondb/anchors.py','scripts/fissiondb/_anchor_schema.py',
                     'scripts/fissiondb/_anchor_ordered.py','scripts/fissiondb/backup.py',
                     'tests/test_anchor_base_tags_native.py','tests/test_anchor_ordered_base.py',
                     'tests/test_fission_base_tags_delivery.py','tests/test_base_tags_builder.py',
                     'tests/test_ingest_journal_audit.py'):
        selected.append((ROOT/relative,Path('source')/relative))
    cases = Path(json.loads((WORK/'config.json').read_text())['cases'])
    selected.append((cases,Path('cases.json')))
    assert len({str(relative) for _,relative in selected}) == len(selected)
    assert all(path.is_file() and path.stat().st_size < 8_000_000 for path,_ in selected)
    assert sum(path.stat().st_size for path,_ in selected) < 30_000_000
    DESTINATION.mkdir()
    manifest = []
    for source, relative in selected:
        target = DESTINATION/relative
        target.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(source,target)
        payload = target.read_bytes()
        digest = hashlib.sha256(payload).hexdigest()
        assert digest == hashlib.sha256(source.read_bytes()).hexdigest()
        manifest.append(dict(path=str(relative),bytes=len(payload),sha256=digest))
    (DESTINATION/'manifest.json').write_text(json.dumps({'files':manifest},indent=2)+'\n')
    record = dict(status='published', directory=str(DESTINATION), files=len(manifest),
                  bytes=sum(row['bytes'] for row in manifest),
                  manifest_sha256=hashlib.sha256((DESTINATION/'manifest.json').read_bytes()).hexdigest())
    with (WORK/'publication.json').open('x') as out:
        json.dump(record,out,indent=2);out.write('\n')
    print(json.dumps(record))


if __name__ == '__main__': main()
