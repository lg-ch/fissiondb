#!/usr/bin/env bash
# Run only after exhaustive truth is complete and other heavy jobs are idle.
set -euo pipefail
repo=/home/chatelet/.codex/worktrees/0e30/FissionDB
study=/home/chatelet/fission-cascade-categories-113m-20261119
runner="$repo/experiments/residual_cascade/category_run.py"
lib="$study/cascade256-categories.so"
exec 9>"$study/controller.lock"
flock -n 9
[[ -f "$study/truth.json" && -f "$study/truth.npz" && -f "$lib" ]]
[[ ! -e "$study/pilot-started" && ! -e "$study/columns" ]]
printf '%s\n' started > "$study/pilot-started"
exec > "$study/pilot.log" 2>&1
trap 'printf "{\"state\":\"failed\",\"line\":%s}\n" "$LINENO" > "$study/pilot-progress.json"' ERR
run_step() {
    local name="$1"
    shift
    printf '{"state":"running","step":"%s"}\n' "$name" > "$study/pilot-progress.json"
    systemd-run --user --wait --pipe --collect --unit="fission-cascade-categories-113m-20261119-$name" \
        -p MemoryMax=1000000000 -p MemorySwapMax=0 -p AllowedCPUs=17 \
        --working-directory="$repo" /usr/bin/python3 -u "$runner" "$@" \
        --study "$study" --library "$lib" --cpu 17
}
run_step build build
for probes in 1536 3072 6144; do
    run_step "pilot-$probes" query --name "pilot-$probes" --split calibration \
        --probes "$probes" --pool 4000 --rerank 400 \
        --cases eq-2 eq-100 eq-10000 in-100-2 and-2-100
done
printf '%s\n' '{"state":"complete"}' > "$study/pilot-progress.json"
