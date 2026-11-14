#!/bin/bash
set -euo pipefail
cd /home/chatelet/.codex/worktrees/0e30/FissionDB
base=/home/chatelet/fission-cascade256-10m-20261114
ref=/home/chatelet/fission-cascade512-10m-20261114/v2-reference-dev.jsonl
python3 experiments/residual_cascade/run.py query --output /home/chatelet/fission-cascade512-10m-20261114 --bits 512 --mode reference --cpu 17 --count 64 --probes 1536 --name v2-reference-dev
for name in baseline early coalesce pipeline both gap1; do
 args=()
 case "$name" in
  early) args=(--early-reject);;
  coalesce) args=(--suffix-io coalesce);;
  pipeline) args=(--suffix-io pipeline);;
  both) args=(--suffix-io pipeline --early-reject);;
  gap1) args=(--suffix-io pipeline --early-reject --gap-pages 1);;
 esac
 python3 experiments/residual_cascade/run.py query --output "$base" --library /tmp/cascade256-v2.so --bits 256 --name "v2-${name}-dev" --cpu 17 --count 64 --probes 1536 --pools 4000 8000 --reference-results "$ref" "${args[@]}"
done
python3 experiments/residual_cascade/run.py query --output /home/chatelet/fission-cascade384-10m-20261114 --bits 384 --name v2-384-dev --cpu 17 --count 64 --probes 1536 --pools 800 1600 3200 --suffix-io pipeline --early-reject --reference-results "$ref"
python3 experiments/residual_cascade/run.py query --output /home/chatelet/fission-cascade512-10m-20261114 --bits 512 --name v2-512-base-dev --cpu 17 --count 64 --probes 1536 --pools 800 --reference-results "$ref"
python3 experiments/residual_cascade/run.py query --output /home/chatelet/fission-cascade512-10m-20261114 --bits 512 --name v2-512-opt-dev --cpu 17 --count 64 --probes 1536 --pools 800 --suffix-io pipeline --early-reject --reference-results "$ref"
