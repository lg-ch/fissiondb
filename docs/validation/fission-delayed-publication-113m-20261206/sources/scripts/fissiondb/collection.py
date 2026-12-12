"""A mapped, local cascade collection with atomic text/vector mutations.

The live delta is bounded. Publication is explicit or scheduled at 60–300s;
opening a collection never rebuilds its immutable vector index.
"""
from contextlib import contextmanager
from pathlib import Path
import ctypes as C
import fcntl
import json
import os
import struct
import threading

from .mapping import IndexMapping
from .native import cascade_library, text_library
from .text import TextIndex, _integer
from .live_hybrid import LiveHybridIndex


def _save(path, value):
    with path.open('x', encoding='utf8') as stream:
        json.dump(value, stream, ensure_ascii=False, allow_nan=False, indent=2)
        stream.write('\n'); stream.flush(); os.fsync(stream.fileno())
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try: os.fsync(fd)
    finally: os.close(fd)


def _member(root, name):
    path = root / name
    if not isinstance(name, str) or Path(name).is_absolute() or '..' in Path(name).parts:
        raise ValueError('Collection members must be relative paths')
    if not path.resolve().is_relative_to(root) or path.is_symlink():
        raise ValueError('Collection member escapes its directory')
    return path


class Collection:
    """One exclusively owned local collection, with shared read sessions."""
    def __init__(self, directory, *, query_sessions=1, cache_bytes=32*1024**2,
                 start_worker=True, probes=None, pool=4000, rerank=400):
        from .cascade import CascadeIndex, read_header
        self.directory = Path(directory).resolve()
        self.mapping = IndexMapping.load(self.directory / 'mapping.json')
        self.dim = self.mapping.dimensions
        self.text = self.vector = self.live = None
        self._lock = threading.RLock()
        self._closed = False
        self._owner = (self.directory / 'collection.lock').open('a+b')
        try:
            fcntl.flock(self._owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            manifest = json.loads((self.directory / 'collection.json').read_text())
            if manifest.get('format') != 'fissiondb-collection-v1':
                raise ValueError('Unsupported collection format')
            self._manifest = manifest
            base = _member(self.directory, manifest['base'])
            data = _member(self.directory, manifest['cascade'])
            header = read_header(data)
            if header['dimensions'] != self.dim:
                raise ValueError('Mapping and stored vector dimension differ')
            columns = {name: (_member(self.directory, value['path']), value['type'])
                       for name, value in manifest['columns'].items()}
            category_maps = {name: dict(pairs) for name, pairs in manifest['category_maps'].items()}
            self.text = TextIndex(self.directory / 'text.db', cache_bytes=cache_bytes,
                                  readers=query_sessions, ordered_fields=self.mapping.ordered_fields,
                                  native_library=text_library())
            self.vector = CascadeIndex.open(data, base,
                expected_text_generation=manifest['base_generation'],
                expected_documents=header['documents'], columns=columns,
                category_maps=category_maps, probes=probes, pool=pool, rerank=rerank)
            self.live = LiveHybridIndex(self.text, self.vector, start_worker=start_worker,
                                       query_sessions=query_sessions, **manifest['live_limits'])
        except BaseException:
            self.close()
            raise

    @classmethod
    def create(cls, directory, mapping, *, refresh_interval=60, max_delta_vectors=100000,
               max_shadow_assignments=4194304, **options):
        """Create an empty typed collection; no hidden training or fake document."""
        from .anchors import AnchorIndex
        from .cascade import CascadeIndex, encoding_for_dimension
        from ._cascade_ranges import bind, kind_id
        mapping = mapping if isinstance(mapping, IndexMapping) else IndexMapping.from_dict(mapping)
        # The immutable scalar category codec cannot represent multi-valued base
        # metadata yet. Do not accept data that a later consolidation would lose.
        if any(field.multi for field in mapping.fields.values()):
            raise ValueError('Cascade collections currently require scalar metadata fields')
        import math
        if isinstance(refresh_interval, bool) or not math.isfinite(refresh_interval) or not 60 <= refresh_interval <= 300:
            raise ValueError('refresh_interval must be in 60..300 seconds')
        _integer(max_delta_vectors, 1, 100000, 'max_delta_vectors')
        _integer(max_shadow_assignments, 1, 4194304, 'max_shadow_assignments')
        if set(options) - {'query_sessions', 'cache_bytes', 'start_worker', 'probes', 'pool', 'rerank'}:
            raise TypeError('Unknown collection runtime option')
        root = Path(directory).resolve()
        root.mkdir(parents=True, exist_ok=False)
        mapping.save(root / 'mapping.json')
        with AnchorIndex.create(root / 'bootstrap', mapping.dimensions, auto_pack_bytes=0):
            pass
        base = root / 'base.f16bin'
        with base.open('xb') as stream:
            stream.write(struct.pack('<II', 0, mapping.dimensions))
            stream.flush(); os.fsync(stream.fileno())
        encoding = encoding_for_dimension(mapping.dimensions)
        library = cascade_library(encoding['prefix_bits'], encoding['total_bits'])
        lib = bind(library, bits=encoding['prefix_bits'])
        data = root / 'cascade'; data.mkdir()
        if lib.sc_build(os.fsencode(root / 'bootstrap'), os.fsencode(root / 'bootstrap/residual'),
                        os.fsencode(base), os.fsencode(data)):
            raise OSError('Cannot create empty cascade')
        columns, mappings = {}, {}
        (root / 'columns').mkdir()
        empty = root / 'columns/.empty'
        empty.touch(exist_ok=False)
        handle = lib.sc_open(os.fsencode(data), os.fsencode(base))
        if not handle:
            raise OSError('Cannot open new empty cascade')
        try:
            for name, field in mapping.fields.items():
                if field.type == 'text':
                    continue
                path = root / 'columns' / (name + '.bin')
                if field.type in ('keyword', 'boolean'):
                    result = lib.sc_category_build(handle, os.fsencode(empty), os.fsencode(path), 1)
                    kind = 'category'; mappings[name] = []
                else:
                    result = lib.sc_range_build(handle, os.fsencode(empty), None, os.fsencode(path), kind_id(field.type))
                    kind = field.type
                if result:
                    raise OSError('Cannot create metadata column: ' + name)
                columns[name] = {'path': str(path.relative_to(root)), 'type': kind}
        finally:
            lib.sc_close(handle)
            empty.unlink()
        with TextIndex(root / 'text.db', ordered_fields=mapping.ordered_fields,
                       cache_bytes=4*1024**2, readers=1, native_library=text_library()) as text:
            text.rebuild_block_max()
            if mapping.ordered_fields:
                text.build_ordered_index()
            generation = text.stats()['generation']
        _save(root / 'collection.json', dict(format='fissiondb-collection-v1', base='base.f16bin',
              cascade='cascade', columns=columns, category_maps=mappings, base_generation=generation,
              live_limits=dict(refresh_interval=refresh_interval, max_delta_vectors=max_delta_vectors,
                               max_shadow_assignments=max_shadow_assignments)))
        collection = cls(root, **options)
        try:
            collection.live.prepare_base()
        except BaseException:
            collection.close()
            raise
        return collection

    def _check(self):
        if self._closed:
            raise RuntimeError('Collection is closed')

    def upsert(self, doc_id, vector, document, *, operation_id, expected_revision=None):
        self._check()
        vector = self.mapping.validate_vector(vector)
        text, metadata = self.mapping.prepare_document(document)
        return self.live.submit_upsert(doc_id, text, vector, metadata,
            operation_id=operation_id, expected_revision=expected_revision)

    def delete(self, doc_id, *, operation_id, expected_revision=None):
        self._check()
        return self.live.submit_delete(doc_id, operation_id=operation_id,
                                       expected_revision=expected_revision)

    def publish(self):
        self._check()
        return self.live.publish()

    def prepare(self):
        """Explicitly resume idempotent base preparation after interrupted setup."""
        self._check()
        return self.live.prepare_base()

    def search(self, vector=None, text=None, *, mode='vector', where=None, top_k=10,
               rank_window=100, lexical_window=None):
        self._check()
        where = self.mapping.validate_where(where)
        top_k = _integer(top_k, 1, 10000, 'top_k')
        if mode in ('text', 'hybrid') and (not self.mapping.text_fields or
                not isinstance(text, str) or not text.strip()):
            raise ValueError('Text retrieval requires mapped text fields and nonempty text')
        if mode == 'text':
            if vector is not None:
                raise ValueError('TEXT search does not accept a vector')
            return self.text.search(text, top_k=top_k, where=where)
        if mode not in ('vector', 'hybrid'):
            raise ValueError('Unknown search mode')
        vector = self.mapping.validate_vector(vector)
        if mode == 'vector':
            if text is not None:
                raise ValueError('VECTOR search does not accept text')
            _, _, details = self.live.search(vector, '', top_k=top_k, rank_window=top_k,
                                             lexical_window=top_k, where=where)
            return details['dense_ids'], details['dense_scores'], details
        if not isinstance(text, str):
            raise ValueError('HYBRID search needs text')
        return self.live.search(vector, text, top_k=top_k, rank_window=max(top_k, rank_window),
                                 lexical_window=lexical_window, where=where)

    @property
    def count(self):
        self._check()
        return self.text.stats()['documents']

    def stats(self):
        self._check()
        memory = self.vector.session_memory()
        return dict(active_count=self.count, dim=self.dim, cells=self.vector.cells,
                    tracked_bytes=memory['shared_bytes'] + memory['private_bytes'] * memory['sessions'],
                    native_memory=memory, text_cache_bytes=self.text.cache_bytes,
                    live=self.live.stats())

    def _metadata(self, c, doc_id):
        result = {}
        for (key,) in c.execute('SELECT key FROM metadata WHERE doc_id=? ORDER BY key', (doc_id,)):
            field, sep, value = key.partition('=')
            spec = self.mapping.fields.get(field)
            if not sep or spec is None or spec.type not in ('keyword', 'boolean'):
                continue
            result[field] = (value == 'true') if spec.type == 'boolean' else value
        if self.mapping.ordered_fields:
            for field, value in c.execute('SELECT field,key FROM ordered_values WHERE doc_id=?', (doc_id,)):
                bits = int.from_bytes(value, 'big')
                if self.mapping.fields[field].type == 'float64':
                    raw = bits ^ (1 << 63) if bits & (1 << 63) else ~bits & ((1 << 64)-1)
                    result[field] = struct.unpack('>d', raw.to_bytes(8, 'big'))[0]
                else:
                    result[field] = bits - (1 << 63)
        return result

    def documents(self, *, start_id=0, limit=50, where=None):
        self._check()
        start_id = _integer(start_id, 0, 2**32-2, 'start_id')
        limit = _integer(limit, 1, 200, 'limit')
        where = self.mapping.validate_where(where)
        with self.text._lease() as c:
            suffix, args = self.text._where(where)
            rows = c.execute('SELECT rowid,body FROM documents AS postings WHERE rowid>=?' +
                             suffix + ' ORDER BY rowid LIMIT ?', [start_id, *args, limit+1]).fetchall()
            result = [dict(id=doc, text=body, metadata=self._metadata(c, doc)) for doc, body in rows[:limit]]
            return dict(rows=result, next_id=rows[-1][0] if len(rows)>limit else None)

    def get_vector(self, doc_id):
        import numpy as np
        self._check()
        doc_id = _integer(doc_id, 0, 2**32-2, 'document ID')
        with self.text._lease() as c:
            if c.execute('SELECT 1 FROM documents WHERE id=?', (doc_id,)).fetchone() is None:
                raise KeyError('Unknown or deleted document')
            row = c.execute('SELECT vector FROM live_vectors WHERE doc_id=?', (doc_id,)).fetchone()
            if row:
                return np.frombuffer(row[0], dtype='<f2').astype('f4')
            if doc_id >= self.vector.documents:
                raise OSError('Document has no matching vector')
            with self.vector.base.open('rb') as stream:
                stream.seek(8 + doc_id*self.dim*2)
                value = stream.read(self.dim*2)
            if len(value) != self.dim*2:
                raise OSError('Truncated base vector')
            return np.frombuffer(value, dtype='<f2').astype('f4')

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            if self.live is not None: self.live.close()
        finally:
            try:
                if self.vector is not None: self.vector.close()
            finally:
                try:
                    if self.text is not None: self.text.close()
                finally:
                    self._owner.close()

    def __enter__(self): return self
    def __exit__(self, *args): self.close()
