#!/usr/bin/env bash
set -euo pipefail
repo=/home/chatelet/.codex/worktrees/0e30/FissionDB
study=/home/chatelet/fission-cascade113m-20261117
runner="$repo/experiments/residual_cascade/static_run.py"
mkdir -p "$study"
exec 9>"$study/controller.lock"
flock -n 9
if [[ -e "$study/started" ]]; then
    printf '%s\n' 'Study already started; inspect progress instead of restarting.' >&2
    exit 2
fi
[[ -f "$study/native-fresh/copy.json" ]]
[[ ! -e "$study/results" ]]
mkdir "$study/results"
printf '%s\n' 'started' > "$study/started"
exec > "$study/run.log" 2>&1
run_step() {
    local label="$1"
    shift
    printf '{"step":"%s","state":"running"}\n' "$label" > "$study/progress.json"
    systemd-run --user --wait --pipe --collect --unit="fission-cascade113m-20261117-$label" \
        -p MemoryMax=1073741824 -p MemorySwapMax=0 -p AllowedCPUs=17 \
        --working-directory="$repo" /usr/bin/python3 -u "$runner" "$@"
    printf '{"step":"%s","state":"complete"}\n' "$label" > "$study/progress.json"
}
trap 'printf "{\"state\":\"failed\",\"line\":%s}\n" "$LINENO" > "$study/progress.json"' ERR
run_step build256 build --bits 256 --output "$study/cascade256"
run_step build512 build --bits 512 --output "$study/cascade512"
# Calibration only; these pilots are excluded from confirmation metrics.
run_step pilot-native query --mode native --bits 512 --library "$study/cascade512/static_cascade.so" \
    --output "$study/results" --name pilot-native --split calibration --count 64
run_step pilot-fresh query --mode native --bits 512 --library "$study/cascade512/static_cascade.so" \
    --residual "$study/native-fresh" --output "$study/results" --name pilot-fresh --split calibration --count 64
run_step pilot512 query --bits 512 --library "$study/cascade512/static_cascade.so" --data "$study/cascade512" \
    --output "$study/results" --name pilot512 --split calibration --count 64 --pools 800 --early-reject
run_step pilot256 query --bits 256 --library "$study/cascade256/static_cascade.so" --data "$study/cascade256" \
    --output "$study/results" --name pilot256 --split calibration --count 64 --pools 4000 8000 16000 --early-reject
# Human/agent review of exact controls precedes the separate final runner.
printf '%s\n' '{"state":"pilot_complete_waiting_review"}' > "$study/progress.json"
