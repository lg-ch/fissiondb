"""Immutable declarations for exact ordered metadata in native live indexes.

The native writer lock must already be held. Publish this small sidecar before
accepting the first vector; native journal records then carry the encoded tags
in the same durable transaction as the vector. Legacy indexes remain readable.
"""
import json
import os
from pathlib import Path
import tempfile

from ._anchor_ordered import schema

FORMAT = 'fissiondb-anchor-ordered-v1'
FILENAME = 'ordered-fields.json'
# Native LiveHeader has a fixed, statically asserted 64-byte layout.
_EMPTY_JOURNAL_BYTES = 64


def save(directory, fields):
    """Publish a new, fsynced declaration without replacing an existing file."""
    directory = Path(directory)
    content = json.dumps({'format': FORMAT, 'fields': dict(fields)},
                         sort_keys=True, separators=(',', ':')) + '\n'
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf8',
                dir=directory, prefix='.ordered-fields-', delete=False) as out:
            temporary = Path(out.name)
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
        os.link(temporary, directory / FILENAME)
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def load(directory, requested, count, float_specs, *, journal_bytes=None):
    """Load immutable types, or declare them before any live journal records.

    A read-only static base may already contain vectors. Its fresh private
    overlay has only the native header, so declaring types cannot reinterpret
    existing metadata. ``journal_bytes`` must come from the locked native state.
    Without that evidence, retain the original empty-index-only restriction.
    """
    path = Path(directory) / FILENAME
    requested = None if requested is None else schema(requested)
    if path.exists() or path.is_symlink():
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 65536:
            raise ValueError('Invalid native ordered metadata declaration')
        record = json.loads(path.read_text(encoding='utf8'))
        if not isinstance(record, dict) or set(record) != {'format', 'fields'} or record['format'] != FORMAT:
            raise ValueError('Unsupported native ordered metadata declaration')
        fields = schema(record['fields'])
        if requested is not None and requested != fields:
            raise ValueError('ordered_fields differs from the immutable saved declaration')
    else:
        fields = requested or {}
        base_tags = Path(directory) / 'base-tags.bin'
        if fields and (base_tags.exists() or base_tags.is_symlink() or
                       (count and journal_bytes != _EMPTY_JOURNAL_BYTES)):
            raise ValueError('Declare ordered_fields on an empty index or fresh private overlay; existing metadata requires a new index')
    if set(fields) & set(float_specs):
        raise ValueError('An exact ordered field cannot also use legacy FloatSpec quantization')
    if fields and not path.exists():
        save(directory, fields)
    return fields
