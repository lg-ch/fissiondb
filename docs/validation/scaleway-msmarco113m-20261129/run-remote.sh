#!/usr/bin/env bash
set -Eeuo pipefail
campaign=/home/ubuntu/fission-avx2-20261128
data="$campaign/msmarco113m"
cd "$data"
mkdir run-once.lock
trap 'rc=$?; printf "%s\n" "$rc" > retrieval.exit_code' EXIT
export PYTHONPATH="$campaign/source/scripts"
python3 verify_rebind.py "$data" > verification.log 2>&1
mkdir results
cat /proc/mdstat > results/mdstat-before.txt
if grep -Eq '(resync|recovery|reshape|check|repair)[[:space:]]*=|DELAYED|PENDING' /proc/mdstat; then exit 22; fi
for pass in a b; do
    sudo systemd-run --wait --collect --unit="fission-scw113m-20261128-$pass" \
        --uid=ubuntu --gid=ubuntu --property=MemoryMax=1000000000 --property=MemorySwapMax=0 \
        --property=AllowedCPUs=2 --property=CPUAffinity=2 \
        --setenv="PYTHONPATH=$PYTHONPATH" --setenv=OMP_NUM_THREADS=1 --setenv=OMP_THREAD_LIMIT=1 \
        --setenv=OPENBLAS_NUM_THREADS=1 --setenv=MKL_NUM_THREADS=1 --setenv=OMP_WAIT_POLICY=PASSIVE \
        --setenv=FISSIONDB_DISABLE_AVX512=1 --setenv=FISSIONDB_ENABLE_AVX512_FLOAT=0 \
        --setenv=FISSIONDB_DISABLE_X86_FLOAT=0 \
        --property="StandardOutput=append:$data/results/pass-$pass-service.log" \
        --property="StandardError=append:$data/results/pass-$pass-service.log" \
        /usr/bin/python3 "$data/bench_crossarch.py" \
        --library "$campaign/source/libfissiondb_cascade_256_512.so" \
        --data "$data/cascade256" --base "$data/base.f16bin" \
        --workload "$data/workload.npz" --reference "$data/reference.jsonl" \
        --output "$data/results/$pass" --source-commit "$(cat "$campaign/source/SOURCE_COMMIT")" \
        --build-flags='-O3 -march=x86-64 -fPIC -Wall -Wextra -Wno-unused-parameter -std=c11 -fopenmp'
done
cat /proc/mdstat > results/mdstat-after.txt
tar -czf retrieval-evidence.tar.gz results verified-and-rebound.json verification.log transfer-manifest.json
