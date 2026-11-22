"""Bounded RRF bridge between TextIndex and the immutable 1024d cascade.

Callers must establish identical stable document IDs and metadata in both stores
before binding. Counts alone cannot establish that relationship. The real-corpus
preparation records a full text-to-vector mapping proof. Subsequent text changes
are rejected by TextIndex.hybrid_search's generation guard until explicitly
rebound; this module does not provide cross-store transactions or live fission.
"""
import ctypes as C
from pathlib import Path
import struct
import threading
from collections.abc import Mapping
from types import MappingProxyType

from range_api import bind, integer, kind_id, search_where


class StaticCascadeQuery:
    """TextIndex.hybrid_search adapter with a real, bounded vector rank window.

    columns maps names to (path, 'category'|'int64'|'float64'|'timestamp').
    category_maps maps each category field's lexical values to native uint32
    codes. Unknown values match nothing. A category column without a mapping
    accepts native integer codes directly. Ordered fields use the exact same
    conditions as TextIndex(ordered_fields=...).
    """
    def __init__(self, library, directory, base, *, expected_text_generation,
                 expected_documents, columns=None, category_maps=None, pages=None,
                 probes=1536, pool=4000, rerank=400):
        self.directory = Path(directory).resolve()
        self.base = Path(base).resolve()
        self.expected_text_generation = integer(expected_text_generation)
        self.documents = integer(expected_documents)
        self.probes, self.pool, self.rerank = map(integer, (probes, pool, rerank))
        if self.expected_text_generation < 0 or self.documents < 1:
            raise ValueError('A verified corpus size and text generation are required')
        if not 1 <= self.probes <= 0xffffffff or not 10 <= self.rerank <= 1000000 or not 2*self.rerank <= self.pool <= 10000000:
            raise ValueError('Invalid cascade search budgets')
        with (self.directory / 'meta.bin').open('rb') as stream:
            header = stream.read(96)
        if len(header) != 96 or struct.unpack('<12Q', header)[5] != self.documents:
            raise ValueError('Vector corpus size does not match the binding')
        bits = struct.unpack('<12Q', header)[1]
        self.lib = bind(Path(library), bits=bits)
        if not hasattr(self.lib, 'sc_query_where_k'):
            raise ValueError('Hybrid retrieval requires the variable-top-k cascade ABI')
        self.index = self
        self.float_specs = MappingProxyType({})
        self.fields, self._opened = {}, []
        self._cardinalities = {}
        self._handle, self._pages = None, None
        self._lock = threading.Lock()
        self.category_maps = dict(category_maps or {})
        canonical = {1: 'int64', 2: 'float64', 3: 'timestamp'}
        self.ordered_fields = MappingProxyType({name: canonical[kind_id(kind)]
            for name, (_, kind) in (columns or {}).items() if kind != 'category'})
        if set(self.category_maps) - {name for name, (_, kind) in (columns or {}).items() if kind == 'category'}:
            raise ValueError('A category mapping needs a category column')
        for mapping in self.category_maps.values():
            if not isinstance(mapping, dict) or any(not 0 <= integer(code) < 0xffffffff for code in mapping.values()):
                raise ValueError('Category mappings require uint32 codes without the missing sentinel')
            if len(set(mapping.values())) != len(mapping):
                raise ValueError('Category mappings must be one-to-one')
        self.category_maps = MappingProxyType({name: MappingProxyType(dict(mapping))
            for name, mapping in self.category_maps.items()})
        try:
            self._handle = self.lib.sc_open(bytes(self.directory), bytes(self.base))
            if not self._handle:
                raise OSError('Cannot open immutable cascade')
            if self.lib.rc_configure_io(self._handle, 2, 32, 0, 1):
                raise OSError('Cannot configure O_DIRECT cascade pipeline')
            for name, (path, kind) in (columns or {}).items():
                opener = self.lib.sc_category_open if kind == 'category' else self.lib.sc_range_open
                handle = opener(self._handle, bytes(Path(path)))
                if not handle:
                    raise OSError('Cannot open metadata column: ' + name)
                self._opened.append((handle, kind))
                self.fields[name] = (handle, kind)
                if kind == 'category':
                    info = (C.c_uint64 * 6)()
                    if self.lib.sc_category_info(handle, info):
                        raise OSError('Invalid categorical directory')
                    self._cardinalities[name] = int(info[2])
                    if name in self.category_maps and any(code >= info[2] for code in self.category_maps[name].values()):
                        raise ValueError('Category mapping exceeds the column cardinality')
            if pages is not None:
                self.lib.sc_prefix_pages_open.argtypes = [C.c_void_p, C.c_char_p]
                self.lib.sc_prefix_pages_open.restype = C.c_void_p
                self.lib.sc_prefix_pages_close.argtypes = [C.c_void_p]
                self.lib.sc_prefix_pages_close.restype = None
                self._pages = self.lib.sc_prefix_pages_open(self._handle, bytes(Path(pages)))
                if not self._pages:
                    raise OSError('Cannot open prefix-page checksums')
        except BaseException:
            self.close()
            raise

    def _where(self, where):
        if where is not None and not isinstance(where, Mapping):
            raise ValueError('where must be a metadata object')
        result = {}
        for name, condition in (where or {}).items():
            if name not in self.fields:
                raise ValueError('Unknown cascade metadata field: ' + str(name))
            if self.fields[name][1] != 'category':
                result[name] = condition
                continue
            mapping = self.category_maps.get(name)
            if isinstance(condition, dict):
                if set(condition) == {'eq'}:
                    values = [condition['eq']]
                elif set(condition) == {'in'} and isinstance(condition['in'], (list, tuple)):
                    values = condition['in']
                elif set(condition) == {'exists'} and condition['exists'] is True:
                    values = self._existing_values(name, mapping)
                else:
                    raise ValueError('Category fields support equality and IN')
            elif isinstance(condition, tuple) and condition == ('exists',):
                values = self._existing_values(name, mapping)
            else:
                values = condition if isinstance(condition, (list, tuple)) else [condition]
            if mapping is not None:
                try:
                    codes = [mapping[v] for v in values if v in mapping]
                except TypeError:
                    raise ValueError('Category values must be scalar') from None
            else:
                codes = [integer(v) for v in values]
            result[name] = {'in': codes}
        return result

    def _existing_values(self, name, mapping):
        if mapping is None or len(mapping) != self._cardinalities[name]:
            raise ValueError('Category existence requires a complete value mapping')
        return list(mapping)

    def search(self, vector, *, top_k=10, where=None):
        if not self._lock.acquire(blocking=False):
            raise RuntimeError('An immutable cascade handle supports one search at a time')
        try:
            if not self._handle:
                raise RuntimeError('Cascade query is closed')
            ids, scores, stats, metadata = search_where(self.lib, self._handle, vector,
                self.fields, self._where(where), pages=self._pages, probes=self.probes,
                pool=self.pool, rerank=self.rerank, top_k=top_k)
            details = {name: getattr(stats, name) for name, _ in stats._fields_}
            details['metadata'] = {name: getattr(metadata, name) for name, _ in metadata._fields_}
            return ids, scores, details
        finally:
            self._lock.release()

    def close(self):
        with self._lock:
            if self._pages:
                self.lib.sc_prefix_pages_close(self._pages)
                self._pages = None
            for handle, kind in self._opened:
                (self.lib.sc_category_close if kind == 'category' else self.lib.sc_range_close)(handle)
            self._opened.clear()
            if self._handle:
                self.lib.sc_close(self._handle)
                self._handle = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
