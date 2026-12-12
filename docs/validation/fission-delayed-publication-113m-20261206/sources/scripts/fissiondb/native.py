"""Resolve prebuilt native components. Never compile during open or search."""
from pathlib import Path

CASCADE_VARIANTS = ((32, 32), (64, 64), (128, 128), (256, 256),
                    (128, 512), (256, 512), (384, 512), (512, 512))


def library_path(component):
    """Return a package library, with a source-checkout fallback for developers."""
    allowed = {'anchor', 'text_bmw'} | {
        f'cascade_{prefix}_{total}' for prefix, total in CASCADE_VARIANTS}
    if component not in allowed:
        raise ValueError('Unknown FissionDB native component')
    name = ('libfission_text_bmw.so' if component == 'text_bmw'
            else 'libfissiondb_' + component + '.so')
    package = Path(__file__).resolve().parent
    for candidate in (package / name, package.parent.parent / name):
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(f'{name} is missing. Install a complete FissionDB wheel '
                            'or run make product in the source checkout.')


def cascade_library(prefix_bits=256, total_bits=512):
    if (prefix_bits, total_bits) not in CASCADE_VARIANTS:
        raise ValueError('Unsupported cascade encoding')
    return library_path(f'cascade_{prefix_bits}_{total_bits}')


def text_library():
    return library_path('text_bmw')
