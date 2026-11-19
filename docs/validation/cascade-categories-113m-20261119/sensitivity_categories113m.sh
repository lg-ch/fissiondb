#!/usr/bin/env bash
# Post-validation probe sensitivity, explicitly not a new held-out test.
set -euo pipefail
repo=/home/chatelet/.codex/worktrees/0e30/FissionDB
study=/home/chatelet/fission-cascade-categories-113m-20261119
exec 9>"$study/controller.lock"
flock -n 9
[[ -f "$study/summary.json" && ! -e "$study/sensitivity-started" ]]
printf '%s\n' started > "$study/sensitivity-started"
exec > "$study/sensitivity.log" 2>&1
cat > "$study/sensitivity-plan.json" <<'JSON'
{
  "reason": "eq-2, eq-100 and in-100-2 reached 94.84375% on the 64 validation queries at 1536 probes, below the requested 95% target.",
  "scope": "Post-validation sensitivity on the SAME 64 queries; not a new held-out confirmation.",
  "cases": ["eq-2", "eq-100", "in-100-2"],
  "probes": 3072,
  "pool": 4000,
  "rerank": 400,
  "cpu": 17,
  "memory_limit_bytes": 1000000000,
  "repeats": 2
}
JSON
run_step() {
    local name="$1" case_name="$2"
    printf '{"state":"running","step":"%s"}\n' "$name" > "$study/sensitivity-progress.json"
    systemd-run --user --wait --pipe --collect --unit="fission-cascade-categories-113m-20261119-$name" \
        -p MemoryMax=1000000000 -p MemorySwapMax=0 -p AllowedCPUs=17 \
        --working-directory="$repo" /usr/bin/python3 -u "$repo/experiments/residual_cascade/category_run.py" query \
        --study "$study" --library "$study/cascade256-categories.so" --cpu 17 \
        --name "$name" --split validation --count 64 --probes 3072 --pool 4000 --rerank 400 --cases "$case_name"
}
trap 'printf "{\"state\":\"failed\",\"line\":%s}\n" "$LINENO" > "$study/sensitivity-progress.json"' ERR
run_step posthoc-eq-2-a eq-2
run_step posthoc-eq-100-a eq-100
run_step posthoc-in-100-2-a in-100-2
run_step posthoc-in-100-2-b in-100-2
run_step posthoc-eq-100-b eq-100
run_step posthoc-eq-2-b eq-2
printf '%s\n' '{"state":"complete"}' > "$study/sensitivity-progress.json"
