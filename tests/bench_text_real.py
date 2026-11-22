"""Real MS MARCO passages: incremental BMW, bounded RAM, resumable scale test.

Uses unmodified segment text; no synthetic padding or full rebuild. Round-robin
256-row batches across shards are deterministic, NOT a uniform random sample.
Run inside a MemoryMax=128M, MemorySwapMax=0 systemd user service.
"""
import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import copy
import gzip
import hashlib
import json
import os
from pathlib import Path
import resource
import shutil
import sqlite3
import threading
import time

from fissiondb import TextIndex
from fissiondb import _text_bmw as bmw


def atomic_json(path, value):
    temporary = path.with_suffix('.tmp')
    with temporary.open('w') as out:
        json.dump(value, out, indent=2)
        out.flush()
        os.fsync(out.fileno())
    os.replace(temporary, path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class PassageStream:
    """Only one input batch is resident. Cursor is saved AFTER engine commit.

    A crash between commit and cursor publication replays at most 256 stable IDs.
    gzip seek on resume replays decompression, never stores the prefix in RAM.
    """
    def __init__(self, paths, cursor=None):
        self.paths = list(paths)
        self.cursor = copy.deepcopy(cursor) if cursor else dict(
            count=0, utf8_bytes=0, shard=0, offsets=[0]*len(paths),
            ended=[False]*len(paths))
        self.files = {}

    def batch(self, limit=256):
        state = self.cursor
        for _ in self.paths:
            shard = state['shard']
            if state['ended'][shard]:
                state['shard'] = (shard+1) % len(self.paths)
                continue
            if shard not in self.files:
                stream = gzip.open(self.paths[shard], 'rb')
                stream.seek(state['offsets'][shard])
                self.files[shard] = stream
            stream = self.files[shard]
            rows = []
            for _ in range(min(256, limit)):
                line = stream.readline(2*1024**2+1)
                if not line:
                    state['ended'][shard] = True
                    stream.close()
                    del self.files[shard]
                    break
                if len(line) > 2*1024**2:
                    raise ValueError('Oversized source JSON line; no silent truncation')
                record = json.loads(line)
                body = record['segment']
                rows.append((state['count'], body, {
                    'source_shard': self.paths[shard].name,
                    'passage_chars': len(body)}))
                state['count'] += 1
                state['utf8_bytes'] += len(body.encode('utf-8'))
                state['offsets'][shard] = stream.tell()
            state['shard'] = (shard+1) % len(self.paths)
            if rows:
                return rows
        return []

    def close(self):
        for stream in self.files.values():
            stream.close()
        self.files.clear()


class DeadlineConnection:
    """Bound both Python BMW seeks and long FTS5 SQL execution."""
    def __init__(self, connection, seconds):
        self.connection = connection
        self.deadline = time.monotonic() + seconds
        connection.set_progress_handler(lambda: int(time.monotonic() > self.deadline), 1000)

    def execute(self, *args, **kwargs):
        if time.monotonic() > self.deadline:
            raise TimeoutError('query deadline exceeded')
        return self.connection.execute(*args, **kwargs)

    def __getattr__(self, key):
        return getattr(self.connection, key)


def timed_search(index, connection, query, backend, seconds):
    proxy = DeadlineConnection(connection, seconds)
    started = time.perf_counter()
    try:
        result = index._search(proxy, query['text'], 10, query.get('where'), 'any', backend)
        return dict(status='ok', ms=(time.perf_counter()-started)*1000,
                    ids=result[0], scores=result[1], counters=result[2])
    except (TimeoutError, sqlite3.OperationalError) as exc:
        if not isinstance(exc, TimeoutError) and 'interrupted' not in str(exc):
            raise
        return dict(status='timeout', ms=(time.perf_counter()-started)*1000)
    finally:
        connection.set_progress_handler(None, 0)
        # SQLite interruption can abort the read transaction. The lease still
        # owns its connection and must be able to roll it back on exit.
        if not connection.in_transaction:
            connection.execute('BEGIN')


def query_panel(path, first_shard):
    panel = []
    with gzip.open(path, 'rb') as src:
        for _ in range(8):
            row = json.loads(next(src))
            panel.append(dict(kind='real_query', id=row['_id'], text=row['text']))
    panel.extend([dict(kind='frequent_term', text='the'),
                  dict(kind='frequent_term', text='information'),
                  dict(kind='filtered_real_query', id=panel[0]['id'], text=panel[0]['text'],
                       where={'passage_chars': ('range', 500, 1500)}),
                  dict(kind='filtered_term', text='the', where={'source_shard': first_shard})])
    return panel


def io_counters():
    return {k: int(v) for k, v in (line.split(':') for line in Path('/proc/self/io').read_text().splitlines())}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--queries', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--target', type=int, default=1_000_000)
    parser.add_argument('--milestones', default='10000,50000,100000,300000,1000000,10000000,100000000')
    parser.add_argument('--reserve-gib', type=float, default=20)
    parser.add_argument('--max-index-gib', type=float, default=50)
    parser.add_argument('--query-timeout', type=float, default=3)
    parser.add_argument('--query-interval', type=float, default=5)
    parser.add_argument('--accept-code-update', action='store_true',
                        help='Archive prior code fingerprints and resume the same corpus/index with reviewed new code')
    args = parser.parse_args()
    assert args.target > 0 and args.reserve_gib >= 1 and args.max_index_gib > 0
    assert args.query_timeout > 0 and args.query_interval > 0
    cg = Path('/sys/fs/cgroup')/Path('/proc/self/cgroup').read_text().strip().split('::')[-1].lstrip('/')
    assert (cg/'memory.max').read_text().strip() == '134217728', 'Requires hard 128 MiB cgroup'
    assert (cg/'memory.swap.max').read_text().strip() == '0', 'Swap must be disabled'
    paths = sorted(args.source.glob('*.json.gz'))
    assert paths, 'No real passage shards found'
    args.output.mkdir(parents=True, exist_ok=True)
    hashes = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in map(Path, [
        'scripts/fissiondb/text.py', 'scripts/fissiondb/_text_bmw.py',
        'scripts/fissiondb/metatypes.py', 'tests/bench_text_real.py'])}
    manifest = dict(shards=[dict(path=str(p.resolve()), size=p.stat().st_size,
                                mtime_ns=p.stat().st_mtime_ns) for p in paths],
                    source_sha256=hashes, queries=str(args.queries.resolve()),
                    panel=query_panel(args.queries, paths[0].name),
                    protocol='Original segment text, 256-document round robin over all shards; '
                    'stable ordinal IDs, not native vector IDs; real source_shard and passage_chars metadata; '
                    'no synthetic padding; BMW initialized empty, maintained at every commit; '
                    '32MiB total SQLite cache, 4 reader connections, one paced live reader; '
                    'hard 128MiB including page cache, no swap; warm/mixed cache, no O_DIRECT; '
                    'FTS5 comparison verifies exact BM25 same-snapshot ranking, not relevance or dense recall. '
                    'Host also runs independent vector benchmarks; timings are not isolated CPU/NVMe performance.')
    manifest_path = args.output/'manifest.json'
    if manifest_path.exists():
        previous = json.loads(manifest_path.read_text())
        current = json.loads(json.dumps(manifest))
        if previous != current:
            assert args.accept_code_update, 'Source/code changed on resume'
            assert ({k: v for k, v in previous.items() if k != 'source_sha256'} ==
                    {k: v for k, v in current.items() if k != 'source_sha256'}), 'Source/protocol changed on resume'
            archive = args.output/f'manifest-before-{time.time_ns()}.json'
            atomic_json(archive, previous)
            atomic_json(manifest_path, manifest)
            with (args.output/'code-updates.jsonl').open('a') as out:
                out.write(json.dumps(dict(unix_time=time.time(), previous_manifest=str(archive),
                                         new_sha256=hashes))+'\n')
    else:
        assert not (args.output/'text.db').exists(), 'Untracked database'
        atomic_json(manifest_path, manifest)
    cursor_path = args.output/'cursor.json'
    cursor = json.loads(cursor_path.read_text()) if cursor_path.exists() else None
    stream = PassageStream(paths, cursor)
    panel = manifest['panel']
    done = threading.Event()
    reader_fault = []
    sample_window = deque(maxlen=128)
    sample_count = 0
    query_log = (args.output/'live-queries.jsonl').open('a', buffering=1)
    progress_log = (args.output/'progress.jsonl').open('a', buffering=1)
    started = time.perf_counter()
    initial_count = stream.cursor['count']
    initial_io = io_counters()

    def emit(stage, **fields):
        memory = {k: (cg/k).read_text().strip() for k in (
            'memory.current', 'memory.peak', 'memory.max', 'memory.swap.max', 'memory.events')}
        after = io_counters()
        row = dict(stage=stage, unix_time=time.time(), documents=stream.cursor['count'],
                   committed_utf8_bytes=stream.cursor['utf8_bytes'],
                   seconds=time.perf_counter()-started, max_rss_bytes=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024,
                   cgroup=memory, io_delta={k: after[k]-initial_io[k] for k in after},
                   disk_free_bytes=shutil.disk_usage(args.output).free, **fields)
        progress_log.write(json.dumps(row)+'\n')
        atomic_json(args.output/'progress.json', row)
        print(json.dumps(row), flush=True)
        return row

    def read_live(index):
        nonlocal sample_count
        try:
            i = 0
            while not done.wait(args.query_interval):
                query = panel[i % len(panel)]
                with index._lease() as c:
                    row = timed_search(index, c, query, 'block-max-wand', args.query_timeout)
                entry = dict(unix_time=time.time(), query=query, **row)
                sample_window.append(entry)
                sample_count += 1
                query_log.write(json.dumps(entry)+'\n')
                i += 1
        except BaseException as exc:
            reader_fault.append(exc)
            done.set()

    def validate(index):
        rows = []
        for query in panel:
            with index._lease() as c:
                accelerated = timed_search(index, c, query, 'block-max-wand', args.query_timeout)
                # A timed-out SQL statement may have aborted the read transaction.
                if not c.in_transaction:
                    c.execute('BEGIN')
                reference = timed_search(index, c, query, 'fts5', args.query_timeout)
                if not c.in_transaction:
                    c.execute('BEGIN')
                equal = None
                if accelerated['status'] == reference['status'] == 'ok':
                    equal = (accelerated['ids'], accelerated['scores']) == (reference['ids'], reference['scores'])
                rows.append(dict(query=query, bmw=accelerated, fts5=reference, exact_equal=equal))
                if equal is False:
                    emit('correctness_failure', pair=rows[-1])
                    raise AssertionError('BMW disagrees with FTS5 on the same snapshot')
        stats = index.stats()
        count = stats['documents']
        return emit('milestone', panel=rows, exact_pairs=sum(r['exact_equal'] is True for r in rows),
                    unverified_pairs=sum(r['exact_equal'] is None for r in rows), stats=stats,
                    database_bytes_per_document=stats['disk_bytes']/max(count, 1),
                    linear_disk_estimate_100m_bytes=stats['disk_bytes']/max(count, 1)*100_000_000,
                    live_query_count=sample_count, recent_live_queries=list(sample_window))

    try:
        with TextIndex(args.output/'text.db', cache_bytes=32*1024**2, readers=4) as index:
            stats = index.stats()
            assert initial_count <= stats['documents'] <= initial_count+256, 'Cursor/database diverged'
            if not stats['block_max_wand']:
                assert stats['documents'] == 0, 'Refuse an unexpected full rebuild'
                index.rebuild_block_max()
            def no_rebuild(*a, **kw):
                raise AssertionError('No full rebuild allowed during real ingestion')
            bmw.rebuild = no_rebuild
            emit('start', target=args.target, resumed_at=initial_count, stats=index.stats())
            milestones = sorted({int(n) for n in args.milestones.split(',')} | {args.target})
            next_log = time.monotonic()+10
            reason = 'target_reached'
            with ThreadPoolExecutor(1) as pool:
                reader = pool.submit(read_live, index)
                try:
                    while stream.cursor['count'] < args.target:
                        if reader_fault:
                            raise reader_fault[0]
                        if (args.output/'pause.request').exists():
                            reason = 'requested_pause'; break
                        db_bytes = sum(p.stat().st_size for p in args.output.glob('text.db*'))
                        if shutil.disk_usage(args.output).free < args.reserve_gib*1024**3:
                            reason = 'free_space_guard'; break
                        if db_bytes >= args.max_index_gib*1024**3:
                            reason = 'index_size_guard'; break
                        ahead = min(n for n in milestones if n > stream.cursor['count'])
                        rows = stream.batch(min(256, ahead-stream.cursor['count']))
                        if not rows:
                            reason = 'source_exhausted'; break
                        batch_started = time.perf_counter()
                        assert index.upsert_batch(rows) == len(rows)
                        atomic_json(cursor_path, stream.cursor)
                        elapsed = time.perf_counter()-batch_started
                        if time.monotonic() >= next_log:
                            stats = index.stats()
                            emit('ingesting', last_batch_seconds=elapsed, stats=stats,
                                 live_query_count=sample_count,
                                 session_documents_per_second=(stream.cursor['count']-initial_count)/(time.perf_counter()-started))
                            next_log = time.monotonic()+10
                        if stream.cursor['count'] == ahead:
                            validate(index)
                finally:
                    done.set()
                    reader.result()
            if reader_fault:
                raise reader_fault[0]
            index.checkpoint()
            emit('complete' if reason == 'target_reached' else 'paused', reason=reason,
                 stats=index.stats(), live_query_count=sample_count,
                 session_documents_per_second=(stream.cursor['count']-initial_count)/(time.perf_counter()-started))
    finally:
        done.set()
        stream.close()
        query_log.close()
        progress_log.close()


if __name__ == '__main__':
    main()
