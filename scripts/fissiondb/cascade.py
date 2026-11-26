"""Installed immutable cascade API, backed by precompiled native variants."""
from pathlib import Path
import ctypes as C
import os

from ._cascade_query import StaticCascadeQuery, read_header
from .native import cascade_library


def encoding_for_dimension(dim):
    if type(dim) is not int or not 1 <= dim <= 1024:
        raise ValueError('Dimension must be an integer in 1..1024')
    transform = max(8, 1 << (dim-1).bit_length())
    quantization = 4 if transform <= 128 else 2 if transform <= 256 else 1
    total = quantization * min(512, transform)
    return dict(dimensions=dim, transform_dim=transform, quantization_bits=quantization,
                total_bits=total, prefix_bits=min(256, total))


class CascadeIndex(StaticCascadeQuery):
    @classmethod
    def open(cls, directory, base, *, expected_text_generation=0,
             expected_documents=None, **options):
        header = read_header(directory)
        library = cascade_library(header['prefix_bits'], header['total_bits'])
        documents = header['documents'] if expected_documents is None else expected_documents
        return cls(library, directory, base, expected_text_generation=expected_text_generation,
                   expected_documents=documents, **options)

    @classmethod
    def from_frozen(cls, index, residual, base, output, *, expected_text_generation=0,
                    **options):
        """Convert a verified frozen index without modifying source cells/files.

        This explicit build can be expensive. The caller supplies original
        vectors and the matching residual index; searches never convert data.
        """
        import struct
        from ._cascade_ranges import bind
        with Path(base).open('rb') as stream:
            raw = stream.read(8)
        if len(raw) != 8:
            raise ValueError('Truncated vector header')
        count, dim = struct.unpack('<II', raw)
        encoding = encoding_for_dimension(dim)
        library = cascade_library(encoding['prefix_bits'], encoding['total_bits'])
        lib = bind(library, bits=encoding['prefix_bits'])
        output = Path(output).resolve()
        output.mkdir(parents=True, exist_ok=False)
        if lib.sc_build(os.fsencode(index), os.fsencode(residual), os.fsencode(base), os.fsencode(output)):
            raise OSError('Cascade conversion failed; incomplete output retained for diagnosis')
        return cls.open(output, base, expected_text_generation=expected_text_generation,
                        expected_documents=count, **options)
