#!/bin/bash
set -euo pipefail
cd /home/chatelet/.codex/worktrees/0e30/FissionDB
refdir=/home/chatelet/fission-cascade512-10m-20261114
ref="$refdir/deep-native-a.jsonl"
for pass in a b; do
 if [ "$pass" = a ]; then order=(native old256 io256 fresh256 bits384 bits512); else order=(bits512 bits384 fresh256 io256 old256 native); fi
 for mode in "${order[@]}"; do
  args=(--cpu 17 --count 512 --probes 1536 --name "deep-${mode}-${pass}")
  case "$mode" in
   native) args+=(--output "$refdir" --bits 512 --mode reference);;
   old256) args+=(--output /home/chatelet/fission-cascade256-10m-20261114 --bits 256 --pools 8000 --reference-results "$ref");;
   io256) args+=(--output /home/chatelet/fission-cascade256-10m-20261114 --bits 256 --library /tmp/cascade256-v2.so --pools 8000 --suffix-io pipeline --early-reject --reference-results "$ref");;
   fresh256) args+=(--output /home/chatelet/fission-cascade256-identity-10m-20261114 --bits 256 --library /tmp/cascade256-v2.so --pools 4000 8000 --suffix-io pipeline --early-reject --reference-results "$ref");;
   bits384) args+=(--output /home/chatelet/fission-cascade384-10m-20261114 --bits 384 --pools 3200 --suffix-io pipeline --early-reject --reference-results "$ref");;
   bits512) args+=(--output "$refdir" --bits 512 --pools 800 --suffix-io pipeline --early-reject --reference-results "$ref");;
  esac
  python3 experiments/residual_cascade/run.py query "${args[@]}"
 done
done
