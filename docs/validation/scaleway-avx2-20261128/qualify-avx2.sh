#!/usr/bin/env bash
# Run from the FissionDB checkout on the x86 test host. No package installation.
set -Eeuo pipefail
umask 077

if (( $# < 1 || $# > 2 )); then
    printf 'Usage: %s NEW_RESULTS_DIRECTORY [CPU]\n' "$0" >&2
    exit 2
fi

repo=$(pwd -P)
for source in Makefile tests/check_x86_kernels.c tests/check_x86_float.c tests/test_cascade_kernel.py; do
    if [[ ! -f "$repo/$source" ]]; then
        printf 'Run this script from the FissionDB checkout; missing %s\n' "$source" >&2
        exit 2
    fi
done
if [[ $(uname -m) != x86_64 ]]; then
    printf 'This qualification requires an x86_64 host.\n' >&2
    exit 2
fi
for program in gcc cc make python3 taskset lscpu lsblk; do
    if ! command -v "$program" >/dev/null 2>&1; then
        printf 'Missing prerequisite: %s (nothing was installed).\n' "$program" >&2
        exit 2
    fi
done

requested_results=$1
if [[ -e "$requested_results" || -L "$requested_results" ]]; then
    printf 'Refusing to overwrite existing results: %s\n' "$requested_results" >&2
    exit 2
fi
mkdir -p -- "$requested_results"
results=$(cd -- "$requested_results" && pwd -P)
trap 'rc=$?; trap - EXIT; printf "%s\n" "$rc" > "$results/run.exit_code"; printf "Finished with exit code %s; results: %s\n" "$rc" "$results"; exit "$rc"' EXIT

# Pick a permitted CPU rather than assuming CPU0 belongs to this process.
cpu=${2:-$(python3 -c 'import os; print(min(os.sched_getaffinity(0)))')}
if [[ ! "$cpu" =~ ^[0-9]+$ ]]; then
    printf 'CPU must be a non-negative integer.\n' >&2
    exit 2
fi

export OMP_NUM_THREADS=1 OMP_THREAD_LIMIT=1 OMP_DYNAMIC=FALSE
export OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1
export FISSIONDB_INGEST_THREADS=1
export FISSIONDB_DISABLE_AVX512=1 FISSIONDB_ENABLE_AVX512_FLOAT=0
export FISSIONDB_DISABLE_X86_FLOAT=0
export FISSIONDB_KERNEL_PYTHON_FLAGS=0 FISSIONDB_KERNEL_EXTRA_CFLAGS=''
export FISSIONDB_RUN_KERNEL_BENCH=0
export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
export PYTHONPATH="$repo/scripts"
export FISSIONDB_ANCHOR_LIBRARY="$repo/libfissiondb_anchor.so"
export TMPDIR="$results/tmp"
mkdir -- "$TMPDIR" "$results/bin"
unset PYTEST_ADDOPTS PYTEST_PLUGINS

printf 'stage\texit_code\tstarted_utc\tfinished_utc\n' > "$results/stages.tsv"
run() {
    local stage=$1 started rc
    shift
    started=$(date -u +%FT%TZ)
    printf '%s: %s\n' "$started" "$stage"
    printf '%q ' "$@" > "$results/$stage.command"
    printf '\n' >> "$results/$stage.command"
    if "$@" > "$results/$stage.log" 2>&1; then rc=0; else rc=$?; fi
    printf '%s\n' "$rc" > "$results/$stage.exit_code"
    printf '%s\t%s\t%s\t%s\n' "$stage" "$rc" "$started" "$(date -u +%FT%TZ)" >> "$results/stages.tsv"
    if (( rc != 0 )); then
        printf 'FAILED: %s (exit %s). See %s/%s.log\n' "$stage" "$rc" "$results" "$stage" >&2
    fi
    return "$rc"
}

inventory() {
    printf 'repository=%s\nselected_cpu=%s\n' "$repo" "$cpu" || return
    printf 'utc='; date -u +%FT%TZ || return
    printf '\nKernel\n'; uname -a || return
    printf '\nSource provenance\n'
    if [[ -e "$repo/.git" ]] && command -v git >/dev/null 2>&1; then
        git rev-parse HEAD || return
        printf '\nCheckout status before build\n'
        git status --short || return
    elif [[ -r "$repo/SOURCE_COMMIT" ]]; then
        printf 'SOURCE_COMMIT='; cat "$repo/SOURCE_COMMIT" || return
    else
        printf 'Missing source provenance: provide SOURCE_COMMIT for an archive without .git.\n' >&2
        return 2
    fi
    if [[ -r "$repo/SOURCE_ARCHIVE_SHA256" ]]; then
        printf '\nSOURCE_ARCHIVE_SHA256 (recorded during transfer)='; cat "$repo/SOURCE_ARCHIVE_SHA256" || return
    elif [[ -r "$repo/ARCHIVE_SHA256" ]]; then
        printf '\nARCHIVE_SHA256 (recorded during transfer)='; cat "$repo/ARCHIVE_SHA256" || return
    else
        printf '\nNo archive SHA-256 provenance file supplied.\n'
    fi
    printf '\nSHA-256 of source files before compilation\n'
    python3 - <<'PY' || return
import hashlib
from pathlib import Path

paths = [Path(name) for name in (
    'Makefile', 'setup.py', 'pyproject.toml', 'README.md', 'LICENSE', 'MANIFEST.in')]
for root in ('src', 'scripts', 'tests'):
    paths.extend(path for path in Path(root).rglob('*')
                 if path.is_file() and '__pycache__' not in path.parts
                 and path.suffix not in ('.pyc', '.pyo', '.o', '.so'))
for path in sorted(set(paths)):
    if path.is_file():
        digest = hashlib.sha256()
        with path.open('rb') as source:
            for block in iter(lambda: source.read(1024 * 1024), b''):
                digest.update(block)
        print(digest.hexdigest(), path.as_posix())
PY
    printf '\nCPU model and flags\n'; lscpu || return
    printf '\nCPU topology and clocks (MHz)\n'
    lscpu -e=CPU,CORE,SOCKET,NODE,ONLINE,MAXMHZ,MINMHZ,MHZ || return
    printf '\nSelected CPU frequency policy (kHz where numeric)\n'
    local field path
    for field in scaling_governor scaling_driver scaling_cur_freq scaling_min_freq scaling_max_freq cpuinfo_min_freq cpuinfo_max_freq; do
        path="/sys/devices/system/cpu/cpu$cpu/cpufreq/$field"
        if [[ -r "$path" ]]; then printf '%s=' "$field"; cat "$path" || return; fi
    done
    printf '\nBlock devices: intentionally no serial numbers\n'
    lsblk -d -b -o NAME,MODEL,SIZE,ROTA,TRAN || return
    printf '\nCompilers\n'; gcc --version || return
    cc --version || return
    printf '\nBuild tools\n'; make --version || return
    python3 --version || return
    printf '\nControls\n'
    printf '%s\n' 'OMP_NUM_THREADS=1 OMP_THREAD_LIMIT=1 OMP_DYNAMIC=FALSE' \
        'OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1' \
        'FISSIONDB_INGEST_THREADS=1 FISSIONDB_DISABLE_AVX512=1' \
        'FISSIONDB_ENABLE_AVX512_FLOAT=0 FISSIONDB_DISABLE_X86_FLOAT=0' \
        'FISSIONDB_KERNEL_PYTHON_FLAGS=0 FISSIONDB_KERNEL_EXTRA_CFLAGS=(empty)' \
        'PYTEST_DISABLE_PLUGIN_AUTOLOAD=1'
}

run 00-affinity taskset -c "$cpu" true
run 01-inventory inventory
run 02-python-dependencies python3 -c 'import numpy, pytest; print("numpy", numpy.__version__); print("pytest", pytest.__version__)'

# Baseline ISA plus per-function runtime dispatch. Do not use -march=native,
# global -mfma, fast-math or -DNDEBUG: those can alter numeric contracts.
cflags='-O3 -march=x86-64 -fPIC -Wall -Wextra -Wno-unused-parameter -std=c11 -fopenmp'
run 03-build make -B -j1 product CC=gcc "CFLAGS=$cflags"
run 04-compile-integer gcc -O2 -std=c11 -march=x86-64 \
    tests/check_x86_kernels.c -o "$results/bin/check-integer"
run 05-compile-float gcc -O3 -std=c11 -march=x86-64 \
    tests/check_x86_float.c -lm -o "$results/bin/check-float"
run 06-check-integer taskset -c "$cpu" "$results/bin/check-integer"
run 07-check-float taskset -c "$cpu" "$results/bin/check-float"
run 08-kernel-tests taskset -c "$cpu" python3 -m pytest -q -rs -p no:cacheprovider \
    --basetemp "$results/pytest-correctness" \
    tests/test_cpu_kernels.py tests/test_float_kernels.py tests/test_cascade_kernel.py

# Unlike bench_x86_kernels.c, these microchecks do not require AVX-512.
# They measure hot buffers and verify exact checksums; they do not measure NVMe.
run 09-cascade-microbench env FISSIONDB_RUN_KERNEL_BENCH=1 \
    taskset -c "$cpu" python3 -m pytest -q -s -rs -p no:cacheprovider \
    --basetemp "$results/pytest-microbench" tests/test_cascade_kernel.py

printf 'Qualification passed. Review skips and timings in %s.\n' "$results"
printf 'This is CPU-kernel validation, not large-corpus recall or disk-latency qualification.\n'
