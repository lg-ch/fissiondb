"""Versioned collection mappings shared by ingestion, queries and the console.

This module validates values; it does not create an index or change an existing
index's encoding. A saved mapping is immutable. Rebuilding an index is required
to change its types or embedding contract. Missing and null fields are both
absent from search; required fields must be present and non-null.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import tempfile
from types import MappingProxyType

from . import _ordered_meta

_FIELD = re.compile(r'[A-Za-z_][A-Za-z0-9_-]{0,127}\Z')
_TYPES = frozenset({'text', 'keyword', 'int64', 'float64', 'timestamp', 'boolean'})
_MAX_FIELDS = 32
_MAX_MAPPING_BYTES = 64 * 1024
_MAX_DOCUMENT_BYTES = 1024 * 1024
_MAX_VALUES = 256


def _bool(value, name):
    if type(value) is not bool:
        raise TypeError(f'{name} must be a boolean')
    return value


def _string(value, name, limit):
    if not isinstance(value, str):
        raise TypeError(f'{name} must be a string')
    if '\x00' in value or '\x01' in value or len(value.encode('utf-8')) > limit:
        raise ValueError(f'{name} contains a forbidden character or exceeds {limit} UTF-8 bytes')
    return value


def validate_index_pattern(value):
    """A bounded name glob, never a filesystem expression or regular expression."""
    value = _string(value, 'index pattern', 256)
    if not value or any((c.isspace() and c != ' ') or ord(c) < 32 or ord(c) == 127 or c in '/\\[]' for c in value):
        raise ValueError('An index pattern must be a name glob using only * and ? wildcards')
    return value


@dataclass(frozen=True)
class FieldSpec:
    type: str
    required: bool = False
    multi: bool = False

    def __post_init__(self):
        if self.type not in _TYPES:
            raise ValueError('Unsupported field type: ' + str(self.type))
        _bool(self.required, 'required')
        _bool(self.multi, 'multi')
        if self.multi and self.type != 'keyword':
            raise ValueError('Only keyword fields may be multi-valued')

    @classmethod
    def from_value(cls, value):
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            return cls(value)
        if not isinstance(value, Mapping) or set(value) - {'type', 'required', 'multi'} or 'type' not in value:
            raise ValueError('A field needs a type and optional required/multi booleans')
        return cls(value['type'], value.get('required', False), value.get('multi', False))

    def to_dict(self):
        return {'type': self.type, 'required': self.required, 'multi': self.multi}


@dataclass(frozen=True, init=False)
class IndexMapping:
    dimensions: int
    model: str
    metric: str
    fields: Mapping
    version: int

    def __init__(self, dimensions, model, fields=None, *, metric='cosine'):
        dimensions = _ordered_meta.integer(dimensions)
        if not 1 <= dimensions <= 1024:
            raise ValueError('Vector dimensions must be in 1..1024')
        model = _string(model, 'embedding model', 512)
        if not model.strip():
            raise ValueError('An explicit embedding model identifier is required')
        if metric != 'cosine':
            raise ValueError('The current mapping supports cosine only')
        fields = {} if fields is None else fields
        if not isinstance(fields, Mapping) or len(fields) > _MAX_FIELDS:
            raise ValueError('fields must be an object with at most 32 entries')
        if any(not isinstance(k, str) or not _FIELD.fullmatch(k) for k in fields):
            raise ValueError('Invalid field name')
        specs = {name: FieldSpec.from_value(value) for name, value in fields.items()}
        object.__setattr__(self, 'dimensions', dimensions)
        object.__setattr__(self, 'model', model)
        object.__setattr__(self, 'metric', metric)
        object.__setattr__(self, 'fields', MappingProxyType(specs))
        object.__setattr__(self, 'version', 1)

    @classmethod
    def from_dict(cls, value):
        if not isinstance(value, Mapping) or set(value) - {'version', 'vector', 'fields'} or 'vector' not in value:
            raise ValueError('Mapping needs vector and optional fields/version')
        version = value.get('version', 1)
        if type(version) is not int or version != 1:
            raise ValueError('Unsupported mapping version')
        vector = value['vector']
        if not isinstance(vector, Mapping) or set(vector) - {'dimensions', 'model', 'metric'} or not {'dimensions', 'model'} <= set(vector):
            raise ValueError('vector needs dimensions, model and optional metric')
        return cls(vector['dimensions'], vector['model'], value.get('fields', {}),
                   metric=vector.get('metric', 'cosine'))

    def to_dict(self):
        return {'version': self.version,
                'vector': {'dimensions': self.dimensions, 'model': self.model, 'metric': self.metric},
                'fields': {name: spec.to_dict() for name, spec in self.fields.items()}}

    @property
    def ordered_fields(self):
        return {name: spec.type for name, spec in self.fields.items()
                if spec.type in _ordered_meta.KINDS}

    @property
    def text_fields(self):
        # Stable ordering survives canonical JSON serialization/reopening.
        return tuple(sorted(name for name, spec in self.fields.items() if spec.type == 'text'))

    def _value(self, field, value):
        spec = self.fields[field]
        if spec.type in ('text', 'keyword'):
            return _string(value, field, _MAX_DOCUMENT_BYTES if spec.type == 'text' else 4096)
        if spec.type == 'boolean':
            return _bool(value, field)
        return _ordered_meta.scalar(value, spec.type)

    def validate_document(self, document):
        """Return a canonical copy; unknown fields and invalid scalar types fail.

        Null optional fields are omitted. Empty keyword lists are omitted too,
        so EXISTS never depends on an empty list's legacy presence-tag behavior.
        Dates become exact signed UTC microseconds; int64 never passes via float.
        """
        if not isinstance(document, Mapping) or len(document) > _MAX_FIELDS:
            raise ValueError('A document must be an object with at most 32 fields')
        unknown = set(document) - set(self.fields)
        if unknown:
            raise ValueError('Unknown document field: ' + str(next(iter(unknown))))
        result = {}
        for name, spec in self.fields.items():
            value = document.get(name)
            if value is None or (spec.multi and isinstance(value, (list, tuple)) and not value):
                if spec.required:
                    raise ValueError('Missing required field: ' + name)
                continue
            if spec.multi:
                if not isinstance(value, (list, tuple)) or len(value) > _MAX_VALUES:
                    raise ValueError(name + ' requires a list of at most 256 keyword values')
                result[name] = list(dict.fromkeys(self._value(name, item) for item in value))
            else:
                result[name] = self._value(name, value)
        if len(json.dumps(result, ensure_ascii=False, allow_nan=False).encode('utf-8')) > _MAX_DOCUMENT_BYTES:
            raise ValueError('Document exceeds 1 MiB of canonical JSON')
        return result

    def prepare_document(self, document):
        """Return (full-text body, exact metadata) for the canonical TextIndex API."""
        canonical = self.validate_document(document)
        text = '\n'.join(canonical[name] for name in self.text_fields if name in canonical)
        metadata = {name: value for name, value in canonical.items() if self.fields[name].type != 'text'}
        return text, metadata

    def validate_vector(self, vector):
        """Validate a finite nonzero numeric vector without normalizing it."""
        import numpy as np
        if not isinstance(vector, (Sequence, np.ndarray)) or isinstance(vector, (str, bytes)):
            raise TypeError('Vector must be a numeric sequence')
        if isinstance(vector, (list, tuple)) and any(isinstance(v, (bool, np.bool_)) for v in vector):
            raise TypeError('Boolean components are not numeric vectors')
        if len(vector) != self.dimensions:
            raise ValueError(f'Expected {self.dimensions} vector components')
        array = np.asarray(vector)
        if array.shape != (self.dimensions,) or array.dtype.kind not in 'fiu':
            raise TypeError('Vector must contain numbers, not booleans, strings or nested arrays')
        # The engine consumes float32; values must remain finite at that boundary.
        with np.errstate(over='ignore', invalid='ignore'):
            array = array.astype(np.float32)
        if not np.isfinite(array).all() or not np.any(array != 0):
            raise ValueError('Vector must remain finite and nonzero in float32')
        return tuple(float(v) for v in array)

    def validate_where(self, where):
        """Compile typed predicates to existing TextIndex/cascade filter objects.

        Only AND across fields is supported. Ordered fields support exact bounds
        and EXISTS; keyword/boolean fields support equality, IN and EXISTS.
        Text matching belongs in SEARCH rather than a metadata predicate.
        """
        if where is None:
            return {}
        if not isinstance(where, Mapping) or len(where) > _MAX_FIELDS:
            raise ValueError('where must have at most 32 fields')
        result = {}
        aliases = _ordered_meta.ALIASES
        for field, condition in where.items():
            if field not in self.fields:
                raise ValueError('Unknown filter field: ' + str(field))
            spec = self.fields[field]
            if spec.type == 'text':
                raise ValueError('Use SEARCH TEXT or HYBRID for text fields')
            if not isinstance(condition, Mapping):
                condition = {'in': condition} if isinstance(condition, (list, tuple)) else {'eq': condition}
            if len(condition) > 8:
                raise ValueError('Too many conditions for field: ' + field)
            predicates = {}
            for op, value in condition.items():
                op = aliases.get(op, op)
                if op in predicates:
                    raise ValueError('Repeated filter operator: ' + str(op))
                predicates[op] = value
            if 'exists' in predicates:
                if len(predicates) != 1 or predicates['exists'] is not True:
                    raise ValueError('Only a standalone EXISTS(field) predicate is supported')
                result[field] = {} if spec.type in _ordered_meta.KINDS else {'exists': True}
                continue
            if spec.type in _ordered_meta.KINDS:
                clean = {}
                for op, value in predicates.items():
                    if op == 'range':
                        if not isinstance(value, (list, tuple)) or len(value) != 2:
                            raise ValueError('range requires two bounds')
                        clean[op] = [self._value(field, item) for item in value]
                    elif op in ('eq', 'gt', 'gte', 'lt', 'lte'):
                        clean[op] = self._value(field, value)
                    else:
                        raise ValueError('Unsupported ordered predicate: ' + str(op))
                # Validate interval semantics, retaining contradictory/empty ranges.
                _ordered_meta.bounds(clean, spec.type)
                result[field] = clean
            else:
                if len(predicates) != 1:
                    raise ValueError('A category field accepts one equality, IN or EXISTS predicate')
                op, value = next(iter(predicates.items()))
                if op == 'eq':
                    result[field] = {'eq': self._value(field, value)}
                elif op == 'in':
                    if not isinstance(value, (list, tuple)) or len(value) > _MAX_VALUES:
                        raise ValueError('IN requires a list of at most 256 values')
                    result[field] = {'in': list(dict.fromkeys(self._value(field, item) for item in value))}
                else:
                    raise ValueError('Unsupported category predicate: ' + str(op))
        return result

    def assert_compatible(self, other, *, mode='vector', fields=()):
        """Validate a search contract, not BM25 statistics or cross-index relevance."""
        if not isinstance(other, IndexMapping):
            raise TypeError('Expected IndexMapping')
        if mode not in ('vector', 'text', 'hybrid'):
            raise ValueError('Unknown search mode')
        if mode != 'text' and (self.dimensions, self.model, self.metric) != (other.dimensions, other.model, other.metric):
            raise ValueError('Indexes use incompatible embedding contracts')
        if mode != 'vector' and self.text_fields != other.text_fields:
            raise ValueError('Indexes use incompatible text field mappings')
        for name in fields:
            if name not in self.fields or name not in other.fields or self.fields[name] != other.fields[name]:
                raise ValueError('Indexes use incompatible field mappings: ' + str(name))

    def save(self, path):
        """Durably create a mapping without replacing an existing different one.

        Re-saving the identical mapping is idempotent and returns False. Creating
        a new mapping returns True. The caller owns collection creation/locking.
        """
        path = Path(path)
        payload = (json.dumps(self.to_dict(), sort_keys=True, ensure_ascii=False, allow_nan=False, indent=2) + '\n').encode('utf-8')
        if len(payload) > _MAX_MAPPING_BYTES:
            raise ValueError('Mapping exceeds 64 KiB')
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            created = True
            try:
                os.link(temporary, path)
            except FileExistsError:
                created = False
                if IndexMapping.load(path).to_dict() != self.to_dict():
                    raise ValueError('Refusing to replace a different mapping; rebuild explicitly') from None
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            return created
        finally:
            os.unlink(temporary)

    @classmethod
    def load(cls, path):
        with Path(path).open('rb') as stream:
            payload = stream.read(_MAX_MAPPING_BYTES + 1)
        if len(payload) > _MAX_MAPPING_BYTES:
            raise ValueError('Mapping exceeds 64 KiB')
        def unique(pairs):
            result = {}
            for name, value in pairs:
                if name in result:
                    raise ValueError('Duplicate mapping key: ' + name)
                result[name] = value
            return result
        return cls.from_dict(json.loads(payload, object_pairs_hook=unique,
            parse_constant=lambda value: (_ for _ in ()).throw(ValueError('Invalid JSON number: ' + value))))
