#!/usr/bin/env python3
"""Build optional filter variants from this checkout, without private artifacts.

Tests build lazily into a process-local temporary directory. The CLI writes a
new explicit output and adjacent build receipt; existing outputs are refused.
Historical benchmark libraries are never opened, copied or modified.
"""
from __future__ import annotations

import argparse
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import platform
import shlex
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
COMMON = ('FROZEN_FILTER_MASK', 'FROZEN_INGEST_GRAPH', 'DEFERRED_GENERATION')
CACHE = COMMON + ('FILTER_POSTING_CACHE',)
FUSION = CACHE + ('FILTER_FUSION',)
ORDERED = FUSION + ('ORDERED_RANK',)
PARALLEL = ORDERED + ('ORDERED_RANK_PARALLEL', 'ORDERED_RANK_DENSE')
VARIANTS = {'baseline': COMMON, 'cache': CACHE, 'fusion': FUSION,
            'ordered': ORDERED, 'ordered-parallel': PARALLEL,
            'ordered-fault': PARALLEL}


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def compile_library(variant, output):
    if variant not in VARIANTS:
        raise ValueError(f'Unknown native variant: {variant}')
    output = Path(output).resolve()
    receipt = output.with_name(output.name + '.build.json')
    log = output.with_name(output.name + '.build.log')
    if any(p.exists() or p.is_symlink() for p in (output, receipt, log)):
        raise FileExistsError('Refusing to overwrite an existing build or receipt')
    output.parent.mkdir(parents=True, exist_ok=True)
    arch = ('-march=armv8.2-a+dotprod+fp16' if platform.machine() == 'aarch64'
            else '-march=x86-64')
    flags = ['-O3', arch, '-fPIC', '-shared', '-std=c11', '-fopenmp',
             '-Wall', '-Wextra', '-Wno-unused-parameter', '-Wl,--no-undefined']
    flags += ['-DFISSIONDB_EXPERIMENTAL_' + flag for flag in VARIANTS[variant]]
    if variant == 'ordered-fault':
        flags.append('-DFISSIONDB_ORDERED_RANK_TEST_ALLOC_FAILURE=0')
    command = [*shlex.split(os.environ.get('CC', 'cc')), *flags,
               str(ROOT/'src/anchor.c'), str(ROOT/'src/anchor_live.c'),
               '-lm', '-fopenmp', '-luring', '-lroaring', '-lxxhash',
               '-lpthread', '-lcurl', '-o', str(output)]
    sources = {str(p.relative_to(ROOT)): sha(p)
               for base in (ROOT/'src', ROOT/'experiments')
               for p in sorted(base.rglob('*'))
               if p.is_file() and p.suffix in ('.c', '.h', '.inc')}
    proof = dict(variant=variant, command=command, source_sha256=sources,
                 scope='Current checkout correctness build; not a historical benchmark binary')
    with log.open('x') as stream:
        result = subprocess.run(command, cwd=ROOT, stdout=stream, stderr=subprocess.STDOUT)
    proof.update(returncode=result.returncode, status='complete' if result.returncode == 0 else 'failed')
    if result.returncode == 0:
        proof['library_sha256'] = sha(output)
    with receipt.open('x') as stream:
        json.dump(proof, stream, indent=2); stream.write('\n')
    if result.returncode:
        raise RuntimeError(f'Native build failed; see {log}')
    return output


@lru_cache(maxsize=1)
def _temporary_root():
    return Path(tempfile.mkdtemp(prefix='fission-filter-native-'))


@lru_cache(maxsize=None)
def build_library(variant):
    """Compile each requested variant once per process, on first use."""
    return compile_library(variant, _temporary_root()/variant/'libfissiondb_anchor.so')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--variant', choices=VARIANTS, default='ordered-parallel')
    parser.add_argument('--output', type=Path, required=True)
    options = parser.parse_args()
    print(compile_library(options.variant, options.output))


if __name__ == '__main__':
    main()
