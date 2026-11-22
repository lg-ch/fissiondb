#!/usr/bin/env python3
"""ABBA regression control for the frozen categorical and new range libraries.

Run this controller outside a Fission systemd service, after other measurements
finish. It creates a new output directory and launches each search in its own
1 GB, zero-swap cgroup. No build, GT generation, or source rewrite is performed.
"""
import argparse
import fcntl
import hashlib
import json
from pathlib import Path

from category_run import DEFAULT_BASE, DEFAULT_DATA
from category_speed import DEFAULT_SOURCE, load_source, rows_from, summarize
from measure_category_speed import idle_snapshot, monitored_run
from run import save
from static_run import digest

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
OLD_LIBRARY = Path('/home/chatelet/fission-cascade-category-speed-20261119/cascade256-fast-v2.so')
NEW_LIBRARY = Path('/home/chatelet/fission-cascade-ranges-113m-20261122/cascade256-ranges-v3.so')
PREFIX_PAGES = Path('/home/chatelet/fission-cascade-category-speed-20261119/prefix-pages.bin')
CASES = (('unfiltered', 1536, False), ('and-2-100', 3072, True))
CPU, COUNT, POOL, RERANK, MEMORY_MAX = 17, 64, 4000, 400, 1_000_000_000


def write_exclusive(path, value):
    with path.open('x') as stream:
        json.dump(value, stream, indent=2)
        stream.write('\n')


def schedule(args):
    entries = []
    token = hashlib.sha256(str(args.output).encode()).hexdigest()[:12]
    for case, probes, paged in CASES:
        for repeat, variant in enumerate(('baseline', 'current', 'current', 'baseline')):
            name = f'{case}-{repeat}-{variant}'
            library = args.baseline if variant == 'baseline' else args.current
            command = ['systemd-run', '--user', '--wait', '--pipe', '--collect',
                '--unit=fission-range-regression-' + token + '-' + name,
                '-p', f'MemoryMax={MEMORY_MAX}', '-p', 'MemorySwapMax=0',
                '-p', f'AllowedCPUs={CPU}', '--working-directory=' + str(REPO),
                '/usr/bin/python3', '-u', str(HERE / 'category_speed.py'), 'run',
                '--source-study', str(args.source_study), '--output', str(args.output),
                '--data', str(args.data), '--base', str(args.base), '--library', str(library),
                '--name', name, '--variant', variant, '--case', case,
                '--probes', str(probes), '--pool', str(POOL), '--rerank', str(RERANK),
                '--cpu', str(CPU), '--split', 'validation', '--count', str(COUNT),
                '--order-seed', str(args.order_seed), '--metadata-io', 'buffered']
            if paged:
                command += ['--prefix-pages', str(args.prefix_pages)]
            entries.append(dict(name=name, case=case, probes=probes, variant=variant,
                paged=paged, library=str(library), command=command))
    return entries


def strict_prefix_comparison(output, entries, prefix_pages):
    """Both libraries use identical readers, so prefix IO must also be equal."""
    failures, reference, rows, compared = [], {}, [], 0
    for entry in entries:
        name = entry['name']
        report = json.loads((output / (name + '.json')).read_text())
        expected_pages = str(prefix_pages) if entry['paged'] else None
        if report['configuration'].get('prefix_pages') != expected_pages:
            failures.append(f'{name}: wrong prefix reader configuration')
        for row in rows_from(output / (name + '.jsonl')):
            key = (row['case'], row['split'], row['probes'], row['pool'], row['rerank'], row['query'])
            rows.append((name, key, row))
            if entry['variant'] == 'baseline':
                reference.setdefault(key, row)
    for name, key, row in rows:
        if row['variant'] == 'baseline':
            continue  # summarize already verifies repeatability within a variant.
        base = reference.get(key)
        if base is None:
            failures.append(f'{name}: missing baseline for strict prefix comparison')
            continue
        compared += 1
        for counter in ('stage1_reads', 'stage1_bytes'):
            if row['stats'][counter] != base['stats'][counter]:
                failures.append(f'{name}: {counter} changed for query {row["query"]}')
    return dict(verified=not failures, failures=failures, comparisons=compared,
                counters=['stage1_reads', 'stage1_bytes'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True, help='New directory; must not exist')
    parser.add_argument('--source-study', type=Path, default=DEFAULT_SOURCE)
    parser.add_argument('--baseline', type=Path, default=OLD_LIBRARY)
    parser.add_argument('--current', type=Path, default=NEW_LIBRARY)
    parser.add_argument('--prefix-pages', type=Path, default=PREFIX_PAGES)
    parser.add_argument('--data', type=Path, default=DEFAULT_DATA)
    parser.add_argument('--base', type=Path, default=DEFAULT_BASE)
    parser.add_argument('--order-seed', type=int, default=191126)
    args = parser.parse_args()
    for name in ('output', 'source_study', 'baseline', 'current', 'prefix_pages', 'data', 'base'):
        setattr(args, name, getattr(args, name).resolve())
    args.output.mkdir(parents=True, exist_ok=False)
    with (args.output / 'controller.lock').open('x+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        entries = schedule(args)
        completed, snapshots, samples = [], [], []
        try:
            initial = idle_snapshot()
            _, _, _, source, metadata, _, _ = load_source(args)
            files = [HERE / name for name in ('measure_range_regression.py', 'category_speed.py',
                'measure_category_speed.py', 'category_run.py', 'run.py', 'static_run.py')]
            files += [args.baseline, args.current, args.prefix_pages]
            files += [args.source_study / name for name in ('truth.npz', 'truth.json',
                'cases.json', 'fields.json', 'columns/build.json')]
            frozen = {str(path): digest(path) for path in files}
            write_exclusive(args.output / 'plan.json', dict(schedule=entries, frozen_sha256=frozen,
                source=source, metadata_source=metadata, initial_state=initial,
                memory_max=MEMORY_MAX, swap_max=0, cpu=CPU, queries=COUNT,
                pool=POOL, rerank=RERANK, split='validation', order='ABBA per case',
                labels={'baseline': str(args.baseline), 'current': str(args.current)},
                notes=['Existing historical categorical GT and query panel, no new holdout.',
                       'Unfiltered has no page sidecar; AND uses the same page sidecar in BOTH variants.',
                       'Large corpus/column files are frozen by identity (device/inode/size/mtime), not a new full scan.',
                       'Libraries, controller dependencies, GT manifests and page sidecar are SHA-256 frozen.',
                       'This controller measures regressions; latency is reported without an arbitrary pass threshold.']))
            for entry in entries:
                snapshots.append(dict(name=entry['name'], **idle_snapshot()))
                save(args.output / 'progress.json', dict(state='running', completed=completed,
                                                        name=entry['name'], case=entry['case']))
                monitored_run(entry['command'], entry['name'], samples)
                snapshots.append(dict(name=entry['name'] + '-after', **idle_snapshot()))
                completed.append(entry['name'])
                save(args.output / 'activity.json', samples)
                save(args.output / 'snapshots.json', snapshots)
            checks = {path: dict(expected=expected, actual=digest(Path(path)))
                      for path, expected in frozen.items()}
            write_exclusive(args.output / 'final-hashes.json', checks)
            if any(v['expected'] != v['actual'] for v in checks.values()):
                raise RuntimeError('A frozen controller, library or study dependency changed')
            _, _, _, final_source, final_metadata, _, _ = load_source(args)
            if final_source != source or final_metadata != metadata:
                raise RuntimeError('Source or categorical column identity changed')
            reports = []
            # summarize binds a variant to its page-sidecar hash. Summarize each
            # case separately, since unfiltered intentionally has no sidecar.
            for case, _, _ in CASES:
                names = [entry['name'] for entry in entries if entry['case'] == case]
                report = summarize(args.output, names, args.source_study, baseline_variant='baseline')
                reports.append(report)
                write_exclusive(args.output / (case + '-summary.json'), report)
            prefix = strict_prefix_comparison(args.output, entries, args.prefix_pages)
            failures = [failure for report in reports for failure in report['failures']] + prefix['failures']
            result = dict(verified=not failures, failures=failures,
                searches=sum(report['searches'] for report in reports),
                comparisons=sum(report['comparisons'] for report in reports),
                results=[row for report in reports for row in report['results']],
                strict_prefix_comparison=prefix, runs=completed,
                notes=['ABBA, same 64 validation queries per run, same query order.',
                       'IDs, scores, candidate counts, and ALL logical IO counters must remain identical.',
                       'Timing, process RSS and total cgroup memory are measured by category_speed.'])
            write_exclusive(args.output / 'summary.json', result)
            if failures:
                raise RuntimeError(failures)
            save(args.output / 'progress.json', dict(state='complete_verified', runs=completed))
            print(json.dumps(result, indent=2), flush=True)
        except BaseException as error:
            save(args.output / 'progress.json', dict(state='failed', completed=completed, error=str(error)))
            raise
        finally:
            save(args.output / 'snapshots.json', snapshots)
            save(args.output / 'activity.json', samples)


if __name__ == '__main__':
    main()
