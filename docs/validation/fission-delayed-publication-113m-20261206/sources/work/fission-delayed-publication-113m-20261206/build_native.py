"""Build a new immutable experimental native snapshot; never replace an attempt."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
EXPECTED_HEAD = 'e807a4485a951f96b70bc35feb24b853b11c73de'


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--attempt', required=True)
    parser.add_argument('--macro', required=True)
    args = parser.parse_args()
    assert re.fullmatch(r'[a-z0-9-]+', args.attempt)
    assert re.fullmatch(r'FISSIONDB_EXPERIMENTAL_[A-Z0-9_]+', args.macro)
    head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    assert head == EXPECTED_HEAD
    output = HERE / args.attempt
    output.mkdir(exist_ok=False)
    snapshot = output / 'source'
    snapshot.mkdir()
    flags = ['-O3', '-march=armv8.2-a+dotprod+fp16', '-fPIC', '-Wall', '-Wextra',
             '-Wno-unused-parameter', '-std=c11', '-fopenmp',
             '-DFISSIONDB_EXPERIMENTAL_FROZEN_ROUTING',
             '-DFISSIONDB_EXPERIMENTAL_FROZEN_FILTER_MASK', '-D' + args.macro]
    sources = ['src/anchor.c', 'src/anchor_live.c', 'experiments/frozen_ingest_graph/router.c']
    links = ['-lm', '-fopenmp', '-luring', '-lroaring', '-lxxhash', '-lpthread', '-lcurl']
    raw = subprocess.check_output(['gcc', *flags, '-MM', *sources], cwd=ROOT, text=True)
    dependencies = set()
    for row in raw.replace('\\\n', ' ').splitlines():
        for name in shlex.split(row.split(':', 1)[1]):
            dependencies.add((ROOT / name).resolve().relative_to(ROOT))
    files = []
    for relative in sorted(dependencies):
        source, target = ROOT / relative, snapshot / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        data = source.read_bytes()
        with target.open('xb') as stream:
            stream.write(data)
        files.append({'path': str(relative), 'bytes': len(data), 'sha256': sha(target)})
    library = output / 'libfission-generation.so'
    command = ['gcc', *flags, '-shared', '-Wl,--no-undefined', '-o', str(library), *sources, *links]
    started = time.monotonic()
    result = subprocess.run(command, cwd=snapshot, text=True, capture_output=True)
    with (output / 'build.log').open('x') as stream:
        stream.write(result.stdout + result.stderr)
    unchanged = all(sha(ROOT / row['path']) == row['sha256'] for row in files)
    proof = {'head': head, 'command': command, 'working_directory': str(snapshot),
             'compiler': subprocess.check_output(['gcc', '--version'], text=True).splitlines()[0],
             'compile_seconds': time.monotonic() - started, 'returncode': result.returncode,
             'files': files, 'source_unchanged_during_build': unchanged,
             'library_sha256': sha(library) if library.exists() else None,
             'scope': 'Experimental prepared generations plus previously tested frozen routing/filter mask.'}
    with (output / 'source-verification.json').open('x') as stream:
        json.dump(proof, stream, indent=2)
        stream.write('\n'); stream.flush(); os.fsync(stream.fileno())
    print(json.dumps({'output': str(output), 'returncode': result.returncode,
                      'dependencies': len(files), 'library_sha256': proof['library_sha256']}))
    result.check_returncode()
    assert unchanged, 'Working sources changed while snapshot was built'


if __name__ == '__main__':
    main()
