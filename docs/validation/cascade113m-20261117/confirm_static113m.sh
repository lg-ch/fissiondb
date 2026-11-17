#!/usr/bin/env bash
set -euo pipefail
repo=/home/chatelet/.codex/worktrees/0e30/FissionDB
study=/home/chatelet/fission-cascade113m-20261117
runner="$repo/experiments/residual_cascade/static_run.py"
exec 9>"$study/confirmation.lock"
flock -n 9
[[ -f "$study/confirmation-plan.json" ]]
[[ ! -e "$study/confirmation-started" ]]
printf '%s\n' 'started' > "$study/confirmation-started"
exec > "$study/confirmation.log" 2>&1
run_step() {
    local name="$1"
    shift
    printf '{"step":"%s","state":"running"}\n' "$name" > "$study/confirmation-progress.json"
    systemd-run --user --wait --pipe --collect --unit="fission-cascade113m-20261117-$name" \
        -p MemoryMax=1073741824 -p MemorySwapMax=0 -p AllowedCPUs=17 \
        --working-directory="$repo" /usr/bin/python3 -u "$runner" query \
        --output "$study/results" --name "$name" --split validation --count 600 \
        --probes 1536 --rerank 400 --cpu 17 "$@"
}
trap 'printf "{\"state\":\"failed\",\"line\":%s}\n" "$LINENO" > "$study/confirmation-progress.json"' ERR
run_step final-native-original-a --mode native --bits 512 --library "$study/cascade512/static_cascade.so"
run_step final-native-fresh-a --mode native --bits 512 --library "$study/cascade512/static_cascade.so" --residual "$study/native-fresh"
run_step final-cascade512-a --bits 512 --library "$study/cascade512/static_cascade.so" --data "$study/cascade512" --pools 800 --early-reject
run_step final-cascade256-a --bits 256 --library "$study/cascade256/static_cascade.so" --data "$study/cascade256" --pools 4000 8000 --early-reject
run_step final-cascade256-b --bits 256 --library "$study/cascade256/static_cascade.so" --data "$study/cascade256" --pools 8000 4000 --early-reject
run_step final-cascade512-b --bits 512 --library "$study/cascade512/static_cascade.so" --data "$study/cascade512" --pools 800 --early-reject
run_step final-native-fresh-b --mode native --bits 512 --library "$study/cascade512/static_cascade.so" --residual "$study/native-fresh"
run_step final-native-original-b --mode native --bits 512 --library "$study/cascade512/static_cascade.so"
/usr/bin/python3 "$repo/experiments/residual_cascade/static_summary.py" "$study/results" \
    --output "$study/results/summary.json" --count 600 --memory-cap 1073741824 \
    --workload /root/mangrove-robust-calibration/workload.npz
printf '%s\n' '{"state":"complete_verified"}' > "$study/confirmation-progress.json"
