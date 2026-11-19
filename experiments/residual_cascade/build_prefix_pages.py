#!/usr/bin/env python3
"""Build a separate prefix-page checksum file without copying/rebuilding an index.

Run in a fresh decimal 1 GB, zero-swap cgroup. --output names the new sidecar
file; --report defaults to OUTPUT.json. Neither existing file is overwritten.
"""
import os
os.environ.update(OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1')
import argparse
import ctypes as C
import fcntl
import json
from pathlib import Path
import time

from category_run import DEFAULT_BASE, DEFAULT_DATA, bind, cgroup_check, identity, inputs
from run import configuration, physical_bytes, resources
from static_run import digest

DEFAULT_STUDY = Path('/home/chatelet/fission-cascade-categories-113m-20261119')


def build(args):
    before_open = cgroup_check()
    source = identity(inputs(args))
    proof_path = args.source_study / 'columns' / 'build.json'
    proof_hash = digest(proof_path)
    if json.loads(proof_path.read_text())['source'] != source:
        raise RuntimeError('Source does not match the completed categorical study')
    hashes = {str(args.library): digest(args.library),
              str(args.data / 'meta.bin'): digest(args.data / 'meta.bin'),
              str(proof_path): proof_hash,
              str(Path(__file__).resolve()): digest(Path(__file__).resolve())}
    report = dict(status='failed', configuration=configuration(args), source=source,
                  source_before=source, input_sha256=hashes, before_open=before_open,
                  affinity=sorted(os.sched_getaffinity(0)),
                  environment={k: os.environ.get(k) for k in
                               ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS')},
                  notes=['Source base, prefix and suffix are identified by device/inode/size/mtime.',
                         'The C builder verifies every original cell checksum while reading the prefix.',
                         'SHA-256 covers library, meta.bin, study proof, driver and output sidecar; '
                         'no extra full scan of the base or suffix.',
                         'Hashing and provenance checks are outside opening/build timers.'])
    lib = bind(args.library)
    lib.sc_prefix_pages_build.argtypes = [C.c_void_p, C.c_char_p]
    lib.sc_prefix_pages_build.restype = C.c_int
    lib.sc_prefix_pages_open.argtypes = [C.c_void_p, C.c_char_p]
    lib.sc_prefix_pages_open.restype = C.c_void_p
    lib.sc_prefix_pages_close.argtypes = [C.c_void_p]
    lib.sc_prefix_pages_close.restype = None
    lib.sc_prefix_pages_info.argtypes = [C.c_void_p, C.POINTER(C.c_uint64)]
    lib.sc_prefix_pages_info.restype = C.c_int
    handle, pages = None, None
    try:
        start = time.perf_counter()
        handle = lib.sc_open(os.fsencode(args.data), os.fsencode(args.base))
        report['opening_seconds'] = time.perf_counter() - start
        if not handle:
            raise RuntimeError('Cannot open source cascade')
        report['after_open'] = resources()
        read_before = physical_bytes()
        start = time.perf_counter()
        code = lib.sc_prefix_pages_build(handle, os.fsencode(args.output))
        report['build_seconds'] = time.perf_counter() - start
        report['build_physical_read_bytes'] = physical_bytes() - read_before
        report['build_return_code'] = code
        report['after_build'] = resources()
        if code:
            raise RuntimeError(f'Prefix-page sidecar build failed: {code}')
        start = time.perf_counter()
        pages = lib.sc_prefix_pages_open(handle, os.fsencode(args.output))
        report['sidecar_opening_seconds'] = time.perf_counter() - start
        if not pages:
            raise RuntimeError('Cannot reopen generated sidecar')
        values = (C.c_uint64 * 3)()
        if lib.sc_prefix_pages_info(pages, values):
            raise RuntimeError('Cannot inspect generated sidecar')
        report['prefix_pages_info'] = dict(zip(
            ('pages', 'resident_bytes', 'file_bytes'), map(int, values)))
        report['after_sidecar_open'] = resources()
        output_before = identity([args.output])
        report['output_sha256'] = digest(args.output)
        report['output'] = identity([args.output])
        if report['output'] != output_before:
            raise RuntimeError('Sidecar changed while hashing')
        report['source_after'] = identity(inputs(args))
        report['source_unchanged'] = report['source_after'] == source
        if not report['source_unchanged']:
            raise RuntimeError('Source identity changed during build')
        if any(digest(Path(path)) != value for path, value in hashes.items()):
            raise RuntimeError('Input hash changed during build')
        report['status'] = 'complete'
    except Exception as error:
        report['error'] = f'{type(error).__name__}: {error}'
        raise
    finally:
        if pages:
            lib.sc_prefix_pages_close(pages)
        if handle:
            lib.sc_close(handle)
        report['after_close'] = resources()
        report['source_after'] = identity(inputs(args))
        report['source_unchanged'] = report['source_after'] == source
        events = dict(line.split() for line in report['after_close']['memory.events'].splitlines())
        report['oom_free'] = int(events['oom']) == int(events['oom_kill']) == 0
        if not report['oom_free'] or not report['source_unchanged']:
            report['status'] = 'failed'
        with args.report.open('x') as stream:
            json.dump(report, stream, indent=2)
            stream.write('\n')
    if report['status'] != 'complete':
        raise RuntimeError('Post-build memory or provenance verification failed')
    print(json.dumps({key: report[key] for key in
          ('status', 'opening_seconds', 'build_seconds', 'sidecar_opening_seconds',
           'prefix_pages_info', 'output_sha256', 'source_unchanged', 'oom_free')}), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--library', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True, help='New sidecar file path')
    parser.add_argument('--report', type=Path, help='New JSON report path (default: OUTPUT.json)')
    parser.add_argument('--source-study', type=Path, default=DEFAULT_STUDY)
    parser.add_argument('--data', type=Path, default=DEFAULT_DATA)
    parser.add_argument('--base', type=Path, default=DEFAULT_BASE)
    parser.add_argument('--cpu', type=int, default=17)
    args = parser.parse_args()
    if args.report is None:
        args.report = Path(str(args.output) + '.json')
    if args.cpu not in os.sched_getaffinity(0):
        parser.error('CPU is unavailable')
    if args.output.resolve() == args.report.resolve():
        parser.error('Output and report must be different files')
    if any(os.path.lexists(path) for path in (args.output, args.report)):
        parser.error('Output or report already exists; neither is overwritten')
    if not args.output.parent.is_dir() or not args.report.parent.is_dir():
        parser.error('Output and report parent directories must already exist')
    os.sched_setaffinity(0, {args.cpu})
    with Path(str(args.output) + '.lock').open('a+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if any(os.path.lexists(path) for path in (args.output, args.report)):
            parser.error('Output or report appeared while acquiring the build lock')
        build(args)


if __name__ == '__main__':
    main()
