#!/usr/bin/env python3
"""Prepare private, proven-equivalent BMW payload layouts for a controlled A/B.

This is an offline experiment, not a live compactor. It requires a quiescent,
checkpointed source. The control is a byte-identical copy of that source. The
second copy changes only sealed payload row IDs and their header references.
No VACUUM is used: rewriting the FTS tables would confound the comparison.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import resource
import sqlite3
import stat
import struct
import time
import uuid

CACHE_KIB = 16 * 1024
STAGING_TABLE = 'fission_payload_repack'
MAX_PAYLOAD_BYTES = 30 * 1024


def quoted(value):
    return '"' + value.replace('"', '""') + '"'


def save(path, value):
    temporary = path.with_suffix(path.suffix + '.tmp')
    with temporary.open('w') as out:
        json.dump(value, out, indent=2); out.write('\n'); out.flush(); os.fsync(out.fileno())
    temporary.replace(path)


def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def identity(path):
    s = path.stat()
    if not stat.S_ISREG(s.st_mode):
        raise ValueError('Source must be a regular SQLite file')
    return dict(device=s.st_dev, inode=s.st_ino, size=s.st_size, mtime_ns=s.st_mtime_ns)


def memory_state():
    group = next(line.split('::',1)[1] for line in Path('/proc/self/cgroup').read_text().splitlines()
                 if line.startswith('0::'))
    directory = Path('/sys/fs/cgroup') / group.lstrip('/')
    return {name:(directory/name).read_text().strip() for name in
            ('memory.max','memory.peak','memory.current','memory.swap.max','memory.events')}


def file_hash(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for data in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(data)
    return digest.hexdigest()


def checkpointed(path):
    for suffix in ('-wal', '-journal'):
        candidate = Path(str(path) + suffix)
        if candidate.exists() and candidate.stat().st_size:
            raise RuntimeError('Source must be quiescent and checkpointed: ' + str(candidate))


def copy_exact(source, target):
    digest = hashlib.sha256()
    with source.open('rb') as incoming, target.open('xb') as outgoing:
        for data in iter(lambda: incoming.read(1024 * 1024), b''):
            digest.update(data); outgoing.write(data)
        outgoing.flush(); os.fsync(outgoing.fileno())
    return digest.hexdigest()


def connect(path, readonly=False):
    connection = sqlite3.connect(path.resolve().as_uri() + ('?mode=ro' if readonly else '?mode=rw'),
                                 uri=True, isolation_level=None)
    connection.execute('PRAGMA cache_size=-' + str(CACHE_KIB))
    connection.execute('PRAGMA mmap_size=0')
    connection.execute('PRAGMA temp_store=FILE')
    if readonly:
        connection.execute('PRAGMA query_only=ON')
    else:
        connection.execute('PRAGMA journal_mode=DELETE')
        connection.execute('PRAGMA synchronous=FULL')
    return connection


def field(digest, value):
    if value is None:
        digest.update(b'n')
    elif isinstance(value, int):
        digest.update(b'i' + struct.pack('<q', value))
    elif isinstance(value, float):
        digest.update(b'f' + struct.pack('<d', value))
    elif isinstance(value, (str, bytes)):
        data = value.encode('utf8') if isinstance(value, str) else value
        digest.update((b't' if isinstance(value, str) else b'b') + struct.pack('<Q', len(data)) + data)
    else:
        raise TypeError(type(value).__name__)


def rows_hash(rows):
    digest = hashlib.sha256(); count = 0
    for row in rows:
        digest.update(struct.pack('<Q', len(row)))
        for value in row:
            field(digest, value)
        count += 1
    return dict(rows=count, sha256=digest.hexdigest())


def structure(connection):
    """Hash stored FTS shadow tables too, without invoking/altering FTS state."""
    result = {}
    schema = connection.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name").fetchall()
    # ALTER TABLE quotes the replacement table name. Its exact columns and
    # index definitions are checked separately; everything else stays verbatim.
    result['schema'] = rows_hash(row for row in schema if row[1] != 'bmw_data')
    result['payload_columns'] = rows_hash(connection.execute('PRAGMA table_info(bmw_data)'))
    tables = connection.execute("SELECT name,sql FROM sqlite_schema WHERE type='table' ORDER BY name").fetchall()
    for name, sql in tables:
        if name in ('bmw_data', 'bmw_headers') or (sql and 'CREATE VIRTUAL TABLE' in sql.upper()):
            continue
        table = quoted(name)
        if sql and 'WITHOUT ROWID' in sql.upper():
            columns = list(connection.execute('PRAGMA table_info(' + table + ')'))
            primary = [r[1] for r in sorted(columns, key=lambda r: r[5]) if r[5]]
            if not primary:
                raise RuntimeError('WITHOUT ROWID table has no primary key')
            order = ','.join(map(quoted, primary))
            query = 'SELECT * FROM ' + table + ' ORDER BY ' + order
        else:
            query = 'SELECT rowid,* FROM ' + table + ' ORDER BY rowid'
        result[name] = rows_hash(connection.execute(query))
    return result


def payload_proof(connection):
    expected = connection.execute('SELECT count(*) FROM bmw_headers').fetchone()[0]
    actual = connection.execute('SELECT count(*) FROM bmw_data').fetchone()[0]
    distinct = connection.execute('SELECT count(DISTINCT block_id) FROM bmw_headers').fetchone()[0]
    if expected != actual or distinct != actual:
        raise RuntimeError('BMW sealed blocks must be referenced exactly once')
    byte_count = 0
    def records():
        nonlocal byte_count
        for row in connection.execute('''SELECT h.term,h.last_id,h.first_id,h.max_tf,h.min_tf,
                h.min_dl,h.max_dl,h.count,CASE WHEN length(d.payload)<=? THEN d.payload END FROM bmw_headers h
                LEFT JOIN bmw_data d ON d.id=h.block_id ORDER BY h.term,h.last_id''', (MAX_PAYLOAD_BYTES,)):
            if not isinstance(row[-1], bytes):
                raise RuntimeError('Missing/invalid payload')
            byte_count += len(row[-1])
            yield row
    result = rows_hash(records())
    if result['rows'] != expected:
        raise RuntimeError('Lost sealed blocks')
    return dict(result, payload_bytes=byte_count)


def validate_schema(connection):
    columns = [(r[1], r[2], r[3], r[5]) for r in connection.execute('PRAGMA table_info(bmw_data)')]
    if columns != [('id', 'INTEGER', 0, 1), ('payload', 'BLOB', 1, 0)]:
        raise RuntimeError('Unsupported sealed payload table schema')
    if connection.execute("SELECT count(*) FROM sqlite_schema WHERE tbl_name='bmw_data' AND type!='table'").fetchone()[0]:
        raise RuntimeError('Unexpected payload table indexes or triggers')
    if connection.execute('PRAGMA foreign_keys').fetchone()[0]:
        raise RuntimeError('Unexpected foreign-key enforcement')
    for (name,) in connection.execute("SELECT name FROM sqlite_schema WHERE type='table'"):
        for key in connection.execute('PRAGMA foreign_key_list(' + quoted(name) + ')'):
            if key[2] == 'bmw_data':
                raise RuntimeError('Unexpected references to payload IDs')
    config = dict(connection.execute('SELECT key,value FROM config'))
    state = json.loads(config['block_max_wand'])
    if (state['format'] not in (3, 4) or state['generation'] != int(config['generation'])
            or not 1 <= state['block_size'] <= 1024):
        raise RuntimeError('Unsupported/stale BMW snapshot')
    return dict(generation=int(config['generation']), state=state,
                application_id=connection.execute('PRAGMA application_id').fetchone()[0],
                user_version=connection.execute('PRAGMA user_version').fetchone()[0])


def compact(connection, progress=None):
    """Publish row-ID remapping atomically; batches hold at most512 payloads."""
    validate_schema(connection)
    if connection.execute("SELECT count(*) FROM sqlite_schema WHERE name=?", (STAGING_TABLE,)).fetchone()[0]:
        raise RuntimeError('Staging name already exists')
    started = time.monotonic(); count = 0; total_bytes = 0
    connection.execute('BEGIN IMMEDIATE')
    try:
        connection.execute('CREATE TEMP TABLE fission_payload_map(old_id INTEGER PRIMARY KEY,new_id INTEGER NOT NULL)')
        connection.execute('CREATE TABLE ' + STAGING_TABLE + '(id INTEGER PRIMARY KEY,payload BLOB NOT NULL)')
        cursor = connection.execute('''SELECT h.block_id,CASE WHEN length(d.payload)<=? THEN d.payload END
            FROM bmw_headers h JOIN bmw_data d ON d.id=h.block_id ORDER BY h.term,h.last_id''', (MAX_PAYLOAD_BYTES,))
        last_report = started
        while True:
            batch = cursor.fetchmany(512)
            if not batch:
                break
            if any(not isinstance(payload, bytes) for _, payload in batch):
                raise RuntimeError('Missing/oversized payload')
            records = [(count+i+1, payload) for i, (_, payload) in enumerate(batch)]
            connection.executemany('INSERT INTO ' + STAGING_TABLE + ' VALUES (?,?)', records)
            connection.executemany('INSERT INTO temp.fission_payload_map VALUES (?,?)',
                                   ((old_id, count+i+1) for i, (old_id, _) in enumerate(batch)))
            count += len(batch); total_bytes += sum(len(payload) for _, payload in batch)
            if progress and time.monotonic() - last_report >= 5:
                progress(dict(stage='packing', blocks=count, payload_bytes=total_bytes,
                              seconds=time.monotonic()-started))
                last_report = time.monotonic()
        expected = connection.execute('SELECT count(*) FROM bmw_headers').fetchone()[0]
        if count != expected or count != connection.execute('SELECT count(*) FROM bmw_data').fetchone()[0]:
            raise RuntimeError('Invalid source references while compacting')
        connection.execute('''UPDATE bmw_headers SET block_id=(SELECT new_id
            FROM temp.fission_payload_map WHERE old_id=bmw_headers.block_id)''')
        connection.execute('DROP TABLE bmw_data')
        connection.execute('ALTER TABLE ' + STAGING_TABLE + ' RENAME TO bmw_data')
        connection.execute('DROP TABLE temp.fission_payload_map')
        connection.execute('COMMIT')
    except BaseException:
        if connection.in_transaction:
            connection.execute('ROLLBACK')
        raise
    return dict(blocks=count, payload_bytes=total_bytes, seconds=time.monotonic()-started)


def prepare(source, output):
    source = source.resolve(); output = output.resolve()
    if output.exists():
        raise FileExistsError(output)
    checkpointed(source); initial = identity(source)
    working = output.with_name('.' + output.name + '.preparing-' + uuid.uuid4().hex)
    working.mkdir(parents=False)
    control = working/'control.db'; packed = working/'compact.db'
    def progress(value):
        save(working/'progress.json', value); print(json.dumps(value), flush=True)
    try:
        progress(dict(stage='copy_control'))
        source_sha = copy_exact(source, control)
        progress(dict(stage='copy_compact'))
        if copy_exact(control, packed) != source_sha or file_hash(control) != source_sha:
            raise RuntimeError('Initial copies are not byte-identical')
        checkpointed(source)
        if identity(source) != initial or file_hash(source) != source_sha:
            raise RuntimeError('Source changed during copying')
        progress(dict(stage='canonical_source_proof'))
        c = connect(control, readonly=True)
        try:
            if c.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
                raise RuntimeError('Control failed quick_check')
            original_journal = c.execute('PRAGMA journal_mode').fetchone()[0]
            state = validate_schema(c); original_payload = payload_proof(c); original_other = structure(c)
        finally:
            c.close()
        c = connect(packed)
        try:
            result = compact(c, progress)
            progress(dict(stage='canonical_compact_proof'))
            new_payload = payload_proof(c); new_other = structure(c)
            if new_payload != original_payload or new_other != original_other or validate_schema(c) != state:
                raise RuntimeError('Compaction changed logical data')
            if c.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
                raise RuntimeError('Compacted database failed quick_check')
            layout = dict(page_size=c.execute('PRAGMA page_size').fetchone()[0],
                          page_count=c.execute('PRAGMA page_count').fetchone()[0],
                          freelist_count=c.execute('PRAGMA freelist_count').fetchone()[0])
            if original_journal not in ('wal', 'delete'):
                raise RuntimeError('Unsupported original journal mode')
            if c.execute('PRAGMA journal_mode=' + original_journal).fetchall() != [(original_journal,)]:
                raise RuntimeError('Cannot restore original journal mode')
        finally:
            c.close()
        checkpointed(source); checkpointed(control); checkpointed(packed)
        if identity(source) != initial or file_hash(source) != source_sha or file_hash(control) != source_sha:
            raise RuntimeError('Source/control changed')
        compact_sha = file_hash(packed)
        canonical = dict(state=state, payload_proof=original_payload, other_table_proof=original_other)
        logical_sha = hashlib.sha256(json.dumps(canonical,sort_keys=True,separators=(',',':')).encode()).hexdigest()
        copies = {
            'control':dict(path=str(output/'control.db'),identity=identity(control),sha256=source_sha,
                logical_sha256=logical_sha,**canonical),
            'compact':dict(path=str(output/'compact.db'),identity=identity(packed),sha256=compact_sha,
                logical_sha256=logical_sha,state=state,payload_proof=new_payload,other_table_proof=new_other)}
        report = dict(verified=True, proof_version=1, source=str(source), source_identity=initial,
            source_sha256=source_sha, control_sha256=source_sha, compact_sha256=compact_sha,
            copies=copies,logical_sha256=logical_sha,
            state=state, journal_mode=original_journal, payload_proof=original_payload, other_table_proof=original_other,
            compaction=result, compact_layout=layout, control_bytes=control.stat().st_size,
            compact_bytes=packed.stat().st_size,
            peak_rss_bytes=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024,
            memory_cgroup=memory_state(),
            notes=['Offline private-copy experiment; source must remain quiescent/checkpointed.',
                   'Control is byte-identical to source; both copies were byte-identical before compaction.',
                   'Only sealed payload row IDs and header block_id references change.',
                   'Payload order follows (term,last_id); this does not promise contiguous filesystem extents.',
                   'No VACUUM or FTS rewriting; all other stored tables and schema are independently hashed.',
                   'Compaction transaction is atomic; only the fully proven directory is published.'])
        save(working/'report.json', report); progress(dict(stage='complete', verified=True))
        sync_directory(working)
        os.rename(working, output)
        sync_directory(output.parent)
        return report
    except BaseException as error:
        save(working/'progress.json', dict(stage='failed', error=repr(error)))
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    report = prepare(args.source, args.output)
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
