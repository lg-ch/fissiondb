"""Standalone wheel-content check, executed outside the checkout with python -I."""
import ctypes
import importlib.resources
import json
from pathlib import Path
import sys

import fissiondb
from fissiondb.native import CASCADE_VARIANTS, cascade_library, library_path, text_library

package = Path(fissiondb.__file__).resolve().parent
if not package.is_relative_to(Path(sys.prefix).resolve()):
    raise AssertionError('Smoke must import FissionDB from the isolated installation')
loaded = []
for prefix, total in CASCADE_VARIANTS:
    path = cascade_library(prefix, total).resolve()
    if path.parent != package:
        raise AssertionError('Native cascade resolved outside the installed package')
    lib = ctypes.CDLL(str(path))
    for function, expected in (('sc_bits', prefix), ('sc_total_bits', total)):
        fn = getattr(lib, function)
        fn.argtypes = []
        fn.restype = ctypes.c_uint32
        if fn() != expected:
            raise AssertionError(f'Incorrect native variant: {path.name} {function}')
    loaded.append(path.name)
for path in (library_path('anchor'), text_library()):
    if path.resolve().parent != package:
        raise AssertionError('Native component resolved outside the installed package')
    ctypes.CDLL(str(path))
assets = importlib.resources.files('fissiondb').joinpath('web')
for filename in ('index.html', 'app.js', 'documents.js', 'style.css'):
    if not assets.joinpath(filename).is_file() or not assets.joinpath(filename).read_bytes():
        raise AssertionError('Missing packaged UI asset: '+filename)
print(json.dumps({'installed_package': str(package), 'native_variants': loaded,
                  'console_assets': 'present'}, sort_keys=True))
