"""Bounded RRF bridge between TextIndex and the immutable dimensional cascade.

Callers must establish identical stable document IDs and metadata in both stores
before binding. Counts alone cannot establish that relationship. The real-corpus
preparation records a full text-to-vector mapping proof. Subsequent text changes
are rejected by TextIndex.hybrid_search's generation guard until explicitly
rebound; this module does not provide cross-store transactions or live fission.
"""
import ctypes as C
import hashlib
import json
from pathlib import Path
import struct
import threading
from collections.abc import Mapping
from types import MappingProxyType

from ._cascade_ranges import bind, integer, kind_id, search_where


def read_header(directory):
    """Read the bounded routing header; native open validates full checksums.

    Format 1 is the unchanged historical 1024d payload. Format 2 records both
    stored bit widths, allowing TQ4/TQ2/TQ1 without discarding source precision.
    """
    with (Path(directory) / 'meta.bin').open('rb') as stream:
        header = stream.read(96)
    if len(header) != 96:
        raise ValueError('Cascade header is truncated')
    values = struct.unpack('<12Q', header)
    magic, version, cells, dim, transform, documents = values[:6]
    if magic != 0x3143535441545352 or not 1 <= dim <= transform <= 1024 or transform < 8 or transform & (transform-1):
        raise ValueError('Invalid cascade dimensions or magic')
    quant = 4 if transform <= 128 else 2 if transform <= 256 else 1
    if version >> 32 == 2:
        bits, total, format_version = int(version & 0xffff), int((version >> 16) & 0xffff), 2
    elif version in (128, 256, 384, 512) and dim == transform == 1024:
        bits, total, format_version = int(version), 512, 1
    else:
        raise ValueError('Unsupported cascade format version')
    if (not 1 <= cells <= 0xffffffff or documents >= 0xffffffff or
        bits not in (32, 64, 128, 256, 384, 512) or bits > total or
        total != quant * min(transform, 512)):
        raise ValueError('Invalid cascade encoded width or counts')
    return dict(dimensions=int(dim), transform_dim=int(transform), prefix_bits=bits,
                total_bits=total, cells=int(cells), documents=int(documents),
                format_version=format_version, quantization_bits=quant)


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
                 probes=None, pool=4000, rerank=400):
        self.directory = Path(directory).resolve()
        self.base = Path(base).resolve()
        self.expected_text_generation = integer(expected_text_generation)
        self._binding_generation = self.expected_text_generation
        self.documents = integer(expected_documents)
        self.pool, self.rerank = map(integer, (pool, rerank))
        if self.expected_text_generation < 0 or self.documents < 0:
            raise ValueError('A verified corpus size and text generation are required')
        header = read_header(self.directory)
        if header['documents'] != self.documents:
            raise ValueError('Vector corpus size does not match the binding')
        self.dim, self.transform_dim = header['dimensions'], header['transform_dim']
        bits, self.residual_bits = header['prefix_bits'], header['total_bits']
        self.vector_bytes = self.dim * 2
        self.cells = header['cells']
        self.probes = min(self.cells, max(64, ((3*self.dim+127)//128)*64)) if probes is None else integer(probes)
        if not 1 <= self.probes <= 0xffffffff or not 10 <= self.rerank <= 1000000 or not 2*self.rerank <= self.pool <= 10000000:
            raise ValueError('Invalid cascade search budgets')
        self.lib = bind(Path(library), bits=bits)
        if hasattr(self.lib, 'sc_total_bits') and self.lib.sc_total_bits() != self.residual_bits:
            raise ValueError('Cascade library encoded width differs from persisted data')
        if not hasattr(self.lib, 'sc_query_where_k'):
            raise ValueError('Hybrid retrieval requires the variable-top-k cascade ABI')
        self.index = self
        self.float_specs = MappingProxyType({})
        self.fields, self._opened = {}, []
        self._cardinalities = {}
        self._handle, self._pages = None, None
        self._shared = None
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
        self._binding_files = {name: self.directory / name
            for name in ('meta.bin', 'prefix.bin', 'suffix.bin')}
        self._binding_files['base'] = self.base
        self._binding_columns = {}
        for name, (path, kind) in (columns or {}).items():
            self._binding_files['column:' + name] = Path(path).resolve()
            self._binding_columns[name] = kind if kind == 'category' else canonical[kind_id(kind)]
        if pages is not None:
            self._binding_files['prefix_pages'] = Path(pages).resolve()
        self._binding_bits = int(bits)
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
            # Metadata directories/checksums are immutable and have no scratch.
            # Their last owner closes them before releasing its native context.
            self.fields = MappingProxyType(self.fields)
            self._shared = dict(lock=threading.Lock(), references=1,
                                opened=self._opened, pages=self._pages)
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
        if self.documents == 0:
            return []  # The immutable base contributes no values; live delta evaluates its own metadata.
        if mapping is None or len(mapping) != self._cardinalities[name]:
            raise ValueError('Category existence requires a complete value mapping')
        return list(mapping)

    def binding_fingerprint(self):
        """Small identity record for a verified immutable binding, not a content proof.

        Rechecking stats detects ordinary replacement/writes. It does not hash
        the large files or establish that text and vectors describe the same
        documents. The recorded initial text generation never advances here.
        """
        files = {}
        for name, path in sorted(self._binding_files.items()):
            stat = path.stat()
            files[name] = dict(path=str(path), device=stat.st_dev, inode=stat.st_ino,
                               size=stat.st_size, mtime_ns=stat.st_mtime_ns)
        with self._binding_files['meta.bin'].open('rb') as stream:
            header = stream.read(96)
        if len(header) != 96:
            raise OSError('Immutable cascade header is truncated')
        mappings = {}
        for name, mapping in sorted(self.category_maps.items()):
            entries = []
            for key, code in mapping.items():
                if key is not None and type(key) not in (str, int, float, bool):
                    raise ValueError('Binding fingerprints require JSON scalar category keys')
                try:
                    encoded = json.dumps(key, allow_nan=False, ensure_ascii=False)
                except (TypeError, ValueError):
                    raise ValueError('Binding fingerprints require finite JSON category keys') from None
                entries.append([type(key).__name__, encoded, int(code)])
            mappings[name] = sorted(entries)
        return dict(format=1, documents=self.documents, cells=self.cells, bits=self._binding_bits,
                    initial_text_generation=self._binding_generation,
                    metadata_header_sha256=hashlib.sha256(header).hexdigest(), files=files,
                    fields=dict(sorted(self._binding_columns.items())), category_maps=mappings)

    def search(self, vector, *, top_k=10, where=None, excl_assignments=None):
        if not self._lock.acquire(blocking=False):
            raise RuntimeError('An immutable cascade handle supports one search at a time')
        try:
            if not self._handle:
                raise RuntimeError('Cascade query is closed')
            ids, scores, stats, metadata = search_where(self.lib, self._handle, vector,
                self.fields, self._where(where), pages=self._pages, probes=self.probes,
                pool=self.pool, rerank=self.rerank, top_k=top_k,
                excl_assignments=excl_assignments)
            details = {name: getattr(stats, name) for name, _ in stats._fields_}
            details['metadata'] = {name: getattr(metadata, name) for name, _ in metadata._fields_}
            return ids, scores, details
        finally:
            self._lock.release()

    def fork(self):
        """Create an independent search session sharing this immutable snapshot.

        Each session has private IO/configuration and an extra 16 MiB of native
        buffers, plus its bounded per-query scratch. Anchors, cell directories,
        checksums and metadata directories are shared. Either parent or child
        may close first. Budgets are copied and can subsequently differ; change
        them only while that session is idle. No file contents are reread.
        """
        with self._lock:
            if not self._handle:
                raise RuntimeError('Cascade query is closed')
            if not hasattr(self.lib, 'sc_fork'):
                raise ValueError('This static library cannot create shared search sessions')
            handle = self.lib.sc_fork(self._handle)
            if not handle:
                raise OSError('Cannot allocate a cascade search session')
            try:
                session = object.__new__(type(self))
                session.__dict__ = self.__dict__.copy()
                session._lock = threading.Lock()
                session._handle = handle
                session.index = session
                with self._shared['lock']:
                    self._shared['references'] += 1
            except BaseException:
                self.lib.sc_close(handle)
                raise
            return session

    def session_memory(self):
        """Native allocation counts, excluding scratch, Python and kernel rings.

        shared_bytes is counted once for this snapshot, private_bytes once per
        open session. These allocation counts are not a measured RSS/PSS limit.
        """
        with self._lock:
            if not self._handle:
                raise RuntimeError('Cascade query is closed')
            if not hasattr(self.lib, 'sc_session_memory'):
                raise ValueError('This static library has no session accounting')
            values = (C.c_uint64 * 3)()
            if self.lib.sc_session_memory(self._handle, values):
                raise OSError('Cannot read session allocation counts')
            metadata_bytes = 0
            for handle, kind in self._opened:
                info = (C.c_uint64 * 6)()
                fn = self.lib.sc_category_info if kind == 'category' else self.lib.sc_range_info
                if fn(handle, info):
                    raise OSError('Cannot read metadata allocation counts')
                metadata_bytes += int(info[4])
            if self._pages:
                info = (C.c_uint64 * 3)()
                self.lib.sc_prefix_pages_info.argtypes = [C.c_void_p, C.POINTER(C.c_uint64)]
                self.lib.sc_prefix_pages_info.restype = C.c_int
                if self.lib.sc_prefix_pages_info(self._pages, info):
                    raise OSError('Cannot read prefix-page allocation counts')
                metadata_bytes += int(info[1])
            return dict(shared_bytes=int(values[0]) + metadata_bytes,
                        private_bytes=int(values[1]), sessions=int(values[2]))

    def iter_assignments(self):
        """Yield authenticated (doc_id, cell, position), one cell at a time.

        Intended only for explicit initial mapping construction, not query time.
        No lock spans a yield; closing the adapter invalidates further reads.
        """
        import numpy as np
        if not hasattr(self.lib, 'sc_assignment_cell'):
            raise ValueError('This static library cannot enumerate assignments')
        for cell in range(self.cells):
            with self._lock:
                if not self._handle:
                    raise RuntimeError('Cascade query is closed')
                count = self.lib.sc_assignment_cell(self._handle, cell, None, 0)
                if count < 0:
                    raise OSError('Cannot read immutable cell count')
                ids = np.empty(count, dtype=np.uint32)
                n = self.lib.sc_assignment_cell(self._handle, cell,
                    ids.ctypes.data_as(C.POINTER(C.c_uint32)), count)
                if n != count:
                    raise OSError('Immutable assignment checksum or ID validation failed')
            for position, doc in enumerate(ids):
                yield int(doc), cell, position

    def _vector_input(self, vector):
        import numpy as np
        vector = np.ascontiguousarray(vector, dtype=np.float32)
        if vector.shape != (self.dim,) or not np.isfinite(vector).all():
            raise ValueError(f'Expected a finite {self.dim}-dimensional vector')
        return vector

    def normalize_vector_f16(self, vector):
        """Return exactly 2*dim bytes of normalized IEEE float16."""
        import numpy as np
        vector = self._vector_input(vector)
        if not hasattr(self.lib, 'sc_normalize_vector_f16'):
            raise ValueError('This static library has no live vector helpers')
        out = np.empty(self.dim, dtype=np.uint16)
        if hasattr(self.lib, 'sc_normalize_vector_f16_dim'):
            error = self.lib.sc_normalize_vector_f16_dim(vector.ctypes.data, out.ctypes.data, self.dim)
        elif self.dim == 1024:
            error = self.lib.sc_normalize_vector_f16(vector.ctypes.data, out.ctypes.data)
        else:
            raise ValueError('This library only supports 1024d live vectors')
        if error:
            raise ValueError('Vector norm must be finite and nonzero')
        return out.astype('<u2', copy=False).tobytes()

    def score_f16_batch(self, vector, packed_vectors):
        """Score at most 1024 packed f16 rows with the base rerank kernel."""
        import numpy as np
        vector = self._vector_input(vector)
        if not hasattr(self.lib, 'sc_score_f16_batch'):
            raise ValueError('This static library has no live vector helpers')
        packed = memoryview(packed_vectors)
        if not packed.c_contiguous or packed.nbytes % self.vector_bytes or packed.nbytes > 1024*self.vector_bytes:
            raise ValueError('Packed vectors must contain at most 1024 complete f16 rows')
        rows = np.frombuffer(packed, dtype='<u2')
        if not rows.dtype.isnative:
            rows = rows.astype(np.uint16)
        scores = np.empty(packed.nbytes // self.vector_bytes, dtype=np.float32)
        if hasattr(self.lib, 'sc_score_f16_batch_dim'):
            error = self.lib.sc_score_f16_batch_dim(vector.ctypes.data, rows.ctypes.data, len(scores), scores.ctypes.data, self.dim)
        elif self.dim == 1024:
            error = self.lib.sc_score_f16_batch(vector.ctypes.data, rows.ctypes.data, len(scores), scores.ctypes.data)
        else:
            raise ValueError('This library only supports 1024d live vectors')
        if error:
            raise ValueError('Invalid query norm or non-finite packed vector')
        return scores

    def close(self):
        with self._lock:
            if self._shared is None:  # Partial construction, including old ABIs.
                if self._pages:
                    self.lib.sc_prefix_pages_close(self._pages)
                    self._pages = None
                for handle, kind in self._opened:
                    (self.lib.sc_category_close if kind == 'category' else self.lib.sc_range_close)(handle)
                self._opened.clear()
            elif self._handle:
                with self._shared['lock']:
                    self._shared['references'] -= 1
                    if self._shared['references'] == 0:
                        if self._shared['pages']:
                            self.lib.sc_prefix_pages_close(self._shared['pages'])
                        for handle, kind in self._shared['opened']:
                            (self.lib.sc_category_close if kind == 'category' else self.lib.sc_range_close)(handle)
                        self._shared['opened'].clear()
            if self._handle:
                self.lib.sc_close(self._handle)
                self._handle = None
            self._pages = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
