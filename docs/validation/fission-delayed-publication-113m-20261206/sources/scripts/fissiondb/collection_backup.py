"""Explicit offline, checksummed snapshots of complete mapped collections.

Restoration verifies every payload before rebinding local file identities.
Neither operation changes source collection data or overwrites an existing
destination. SQLite read-only backup may update transient WAL read marks in the
source -shm file; the source database, committed WAL and immutable files are not
rewritten.
"""
from contextlib import closing, contextmanager
from pathlib import Path
import ctypes as C
import ctypes.util
import fcntl
import hashlib
import json
import os
import sqlite3
import struct

from .collection import _member, _save
from .backup import _copy, _sync_directory


@contextmanager
def offline(directory):
    root = Path(directory).resolve(strict=True)
    locks = []
    try:
        for name in ('collection.lock', 'text.db.live.lock'):
            path = root / name
            if path.is_symlink():
                raise ValueError('Collection lock cannot be a symlink')
            stream = path.open('a+b'); locks.append(stream)
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError('Close the collection before offline maintenance') from None
        yield root
    finally:
        for stream in reversed(locks): stream.close()


def _inventory(root):
    manifest = json.loads((root / 'collection.json').read_text())
    if manifest.get('format') != 'fissiondb-collection-v1':
        raise ValueError('Unsupported collection format')
    names = {'collection.json', 'mapping.json', manifest['base']}
    data = manifest['cascade']
    names.update(str(Path(data)/name) for name in ('meta.bin', 'prefix.bin', 'suffix.bin'))
    names.update(column['path'] for column in manifest['columns'].values())
    if not _member(root, 'text.db').is_file():
        raise ValueError('Missing collection file: text.db')
    for name in names:
        if not _member(root, name).is_file():
            raise ValueError('Missing collection file: ' + name)
    return manifest, names


def _checksum(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        while block := stream.read(1024*1024): digest.update(block)
    return dict(size=path.stat().st_size, sha256=digest.hexdigest())


def _destination(source, destination):
    target = Path(destination).resolve()
    if target == source or target.is_relative_to(source) or source.is_relative_to(target):
        raise ValueError('Snapshot and collection directories must be independent')
    target.mkdir(parents=True, exist_ok=False)
    return target


def create(directory, destination):
    """Copy an offline collection, including committed and pending mutations."""
    with offline(directory) as root:
        _, names = _inventory(root)
        target = _destination(root, destination)
        files = {}
        for name in sorted(names):
            files[name] = _copy(_member(root, name), _member(target, name))
        # SQLite backup captures committed WAL frames. Copying only text.db
        # would silently discard acknowledged mutations still in the WAL.
        with closing(sqlite3.connect((root/'text.db').as_uri()+'?mode=ro', uri=True)) as source:
            with closing(sqlite3.connect(target/'text.db')) as dest:
                source.backup(dest, pages=256)
                dest.execute('PRAGMA journal_mode=DELETE')
        with (target/'text.db').open('rb') as stream: os.fsync(stream.fileno())
        files['text.db'] = _checksum(target/'text.db')
        for parent, _, _ in os.walk(target, topdown=False): _sync_directory(parent)
        _save(target/'snapshot.json', dict(format='fissiondb-collection-snapshot-v1', files=files))
        return target


class _XXH:
    def __init__(self):
        self.lib = C.CDLL(ctypes.util.find_library('xxhash') or 'libxxhash.so.0')
        for name, args, restype in (
            ('XXH64', [C.c_void_p, C.c_size_t, C.c_uint64], C.c_uint64),
            ('XXH64_createState', [], C.c_void_p),
            ('XXH64_reset', [C.c_void_p, C.c_uint64], C.c_int),
            ('XXH64_update', [C.c_void_p, C.c_void_p, C.c_size_t], C.c_int),
            ('XXH64_digest', [C.c_void_p], C.c_uint64),
            ('XXH64_freeState', [C.c_void_p], C.c_int)):
            function = getattr(self.lib, name); function.argtypes=args; function.restype=restype

    def bytes(self, value, seed=0):
        return self.lib.XXH64(value, len(value), seed)

    def region(self, path, offset, length, seed=0):
        state = self.lib.XXH64_createState()
        if not state: raise MemoryError('Cannot allocate checksum state')
        try:
            if self.lib.XXH64_reset(state, seed): raise OSError('Checksum initialization failed')
            with path.open('rb') as stream:
                stream.seek(offset)
                while length:
                    block = stream.read(min(length, 1024*1024))
                    if not block: raise OSError('Truncated checksummed file')
                    if self.lib.XXH64_update(state, block, len(block)): raise OSError('Checksum update failed')
                    length -= len(block)
            return self.lib.XXH64_digest(state)
        finally:
            self.lib.XXH64_freeState(state)


def _rebind_files(root, manifest):
    """Only after full SHA verification of an independent restored copy."""
    h = _XXH()
    meta = _member(root, str(Path(manifest['cascade'])/'meta.bin'))
    with meta.open('rb') as stream: header = list(struct.unpack('<12Q', stream.read(96)))
    size = meta.stat().st_size
    with meta.open('rb') as stream:
        stream.seek(size-8); saved = struct.unpack('<Q', stream.read(8))[0]
    if h.region(meta, 0, size-8) != saved:
        raise OSError('Cascade metadata checksum mismatch')
    cells, dim, suffix = header[2], header[3], header[8]
    if size != 96+cells*(32+dim+4)+(suffix//4096)*8+8:
        raise ValueError('Unsupported cascade metadata layout')
    def fingerprint():
        value = h.region(meta, 0, 96, 0x3154414353434946)
        value = h.region(meta, 96, cells*32, value)
        value = h.region(meta, 96+cells*32, cells*dim, value)
        return h.region(meta, 96+cells*(32+dim+4), suffix//4096*8, value)
    before = fingerprint()
    base = _member(root, manifest['base']).stat()
    if base.st_size != header[9]: raise OSError('Restored vector size differs')
    header[10], header[11] = base.st_dev, base.st_ino
    with meta.open('r+b') as stream:
        stream.write(struct.pack('<12Q', *header)); stream.flush()
        checksum = h.region(meta, 0, size-8)
        stream.seek(size-8); stream.write(struct.pack('<Q', checksum))
        stream.flush(); os.fsync(stream.fileno())
    after = fingerprint()
    for column in manifest['columns'].values():
        path = _member(root, column['path'])
        with path.open('rb') as stream: ch = list(struct.unpack('<9Q', stream.read(72)))
        category = column['type'] == 'category'
        magic = 0x3154414353434946 if category else 0x31474e4152435346
        if ch[0] != magic or ch[1] != 1 or ch[2] != before or ch[4] != cells or ch[8]:
            raise ValueError('Metadata column binding differs from the snapshot')
        directory_bytes = cells*(32 if category else 48)
        old_checksum = ch[7]; ch[7] = 0
        expected = h.region(path, 72, directory_bytes, h.bytes(struct.pack('<9Q', *ch)))
        if category: expected = h.region(path, 72+directory_bytes, ch[5]*16, expected)
        if old_checksum != expected: raise OSError('Metadata directory checksum mismatch')
        ch[2] = after
        checksum = h.region(path, 72, directory_bytes, h.bytes(struct.pack('<9Q', *ch)))
        if category: checksum = h.region(path, 72+directory_bytes, ch[5]*16, checksum)
        ch[7] = checksum
        with path.open('r+b') as stream:
            stream.write(struct.pack('<9Q', *ch)); stream.flush(); os.fsync(stream.fileno())


def restore(snapshot, destination):
    """Restore independently and publish the original manifest after validation.

    The destination owner lock excludes Collection opens throughout copying,
    rebinding and validation. Failed output remains undiscoverable for diagnosis.
    """
    from .cascade import CascadeIndex, read_header
    from .live_hybrid import LiveHybridIndex
    from .mapping import IndexMapping
    from .native import text_library
    from .text import TextIndex
    source = Path(snapshot).resolve(strict=True)
    record = json.loads((source/'snapshot.json').read_text())
    if record.get('format') != 'fissiondb-collection-snapshot-v1':
        raise ValueError('Unsupported snapshot format')
    manifest, names = _inventory(source)
    names.add('text.db')
    if set(record['files']) != names:
        raise ValueError('Snapshot inventory does not match collection manifest')
    target = _destination(source, destination)
    with (target/'collection.lock').open('a+b') as owner:
        fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        staged_manifest = target/'.collection.json.restoring'
        for name in sorted(names):
            output = staged_manifest if name == 'collection.json' else _member(target, name)
            if _copy(_member(source, name), output) != record['files'][name]:
                raise OSError('Snapshot checksum mismatch: ' + name)
        # Use the verified bytes, and preserve those same bytes for publication.
        manifest = json.loads(staged_manifest.read_text())
        _rebind_files(target, manifest)
        mapping = IndexMapping.load(target/'mapping.json')
        base, data = _member(target, manifest['base']), _member(target, manifest['cascade'])
        header = read_header(data)
        if header['dimensions'] != mapping.dimensions:
            raise ValueError('Mapping and stored vector dimension differ')
        columns = {name: (_member(target, item['path']), item['type'])
                   for name, item in manifest['columns'].items()}
        categories = {name: dict(pairs) for name, pairs in manifest['category_maps'].items()}
        with CascadeIndex.open(data, base, expected_text_generation=manifest['base_generation'],
                 expected_documents=header['documents'], columns=columns, category_maps=categories) as vector:
            binding = json.dumps(vector.binding_fingerprint(), sort_keys=True, separators=(',', ':'),
                                 ensure_ascii=False, allow_nan=False)
            with closing(sqlite3.connect(target/'text.db')) as db:
                db.execute('PRAGMA synchronous=FULL')
                result = db.execute('UPDATE live_state SET binding=? WHERE id=1', (binding,))
                if result.rowcount != 1: raise ValueError('Missing live state in snapshot')
                db.commit()
            # Validate the complete coordinator without making the collection
            # discoverable or releasing ownership to another opener first.
            with TextIndex(target/'text.db', ordered_fields=mapping.ordered_fields,
                           native_library=text_library(), cache_bytes=4*1024**2, readers=1) as text:
                with LiveHybridIndex(text, vector, start_worker=False, **manifest['live_limits']):
                    pass
        for parent, _, _ in os.walk(target, topdown=False): _sync_directory(parent)
        os.rename(staged_manifest, target/'collection.json')
        _sync_directory(target)
        _sync_directory(target.parent)
    return target
