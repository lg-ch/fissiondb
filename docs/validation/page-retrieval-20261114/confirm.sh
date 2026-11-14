#!/bin/bash
set -euo pipefail
cd /home/chatelet/.codex/worktrees/0e30/FissionDB
out=/home/chatelet/fission-cascade256-10m-20261114
python3 experiments/residual_cascade/run.py query --output "$out" --bits 256 --mode reference --name confirm-reference-a --cpu 17 --count 512 --probes 1536
python3 experiments/residual_cascade/run.py query --output "$out" --bits 256 --name confirm-cascade-a --cpu 17 --count 512 --probes 1536 --pools 4000 8000 --reference-results "$out/confirm-reference-a.jsonl"
python3 experiments/residual_cascade/run.py query --output "$out" --bits 256 --name confirm-cascade-b --cpu 17 --count 512 --probes 1536 --pools 8000 4000 --reference-results "$out/confirm-reference-a.jsonl"
python3 experiments/residual_cascade/run.py query --output "$out" --bits 256 --mode reference --name confirm-reference-b --cpu 17 --count 512 --probes 1536
