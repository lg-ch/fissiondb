"""Compatibility alias for old benchmark imports; implementation lives in fissiondb."""
import sys
try:
    from fissiondb import _cascade_ranges as _implementation
except ModuleNotFoundError as exc:
    if exc.name != 'fissiondb':
        raise
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
    from fissiondb import _cascade_ranges as _implementation

# importlib.exec_module users retain the wrapper object; ordinary imports and
# monkeypatches get the canonical module, including its function globals.
globals().update({name: value for name, value in vars(_implementation).items()
                  if not name.startswith('__')})
sys.modules[__name__] = _implementation
