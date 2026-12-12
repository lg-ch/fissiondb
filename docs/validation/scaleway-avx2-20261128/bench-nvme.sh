#!/usr/bin/env bash
# Disposable filesystem file only: no raw-device writes or global cache eviction.
set -Eeuo pipefail
umask 077
out=${1:?Usage: bench-nvme.sh NEW_OUTPUT_DIRECTORY}
[[ ! -e "$out" ]] || { echo 'Output already exists; refusing to repeat.' >&2; exit 2; }
mkdir -p "$out"
out=$(realpath "$out")
data="$out/fio-disposable-8g.bin"
trap 'rc=$?; printf "%s\n" "$rc" > "$out/exit_code"' EXIT
command -v fio >/dev/null
fio --version > "$out/version.txt"
df -B1 "$out" > "$out/filesystem.txt"
findmnt -T "$out" -o SOURCE,FSTYPE,OPTIONS >> "$out/filesystem.txt"
lsblk -b -o NAME,TYPE,SIZE,ROTA,MODEL,MOUNTPOINTS > "$out/block-devices.txt"
cat /proc/mdstat > "$out/mdstat.txt"
[[ $(df --output=avail -B1 "$out" | tail -1) -gt 12884901888 ]]
fio --name=prepare --filename="$data" --size=8G --rw=write --bs=1M \
    --direct=1 --ioengine=libaio --iodepth=16 --numjobs=1 --end_fsync=1 \
    --refill_buffers=1 --group_reporting=1 --output-format=json \
    --output="$out/prepare.json"
for spec in 'read 1M 1' 'read 1M 32' 'randread 64k 1' 'randread 64k 8' 'randread 64k 32' 'randread 4k 32'; do
    read -r mode bs depth <<< "$spec"
    label="${mode}-${bs}-qd${depth}"
    printf '%s %s\n' "$(date -u +%FT%TZ)" "$label"
    fio --name="$label" --filename="$data" --size=8G --rw="$mode" --bs="$bs" \
        --direct=1 --ioengine=libaio --iodepth="$depth" --numjobs=1 \
        --readonly --allow_file_create=0 --time_based=1 --runtime=20 --ramp_time=3 \
        --randrepeat=1 --randseed=20261128 --group_reporting=1 \
        --output-format=json --output="$out/$label.json"
done
python3 - "$out" <<'PY'
import json, pathlib, sys
p = pathlib.Path(sys.argv[1])
rows = []
for f in sorted(p.glob('*.json')):
    if f.name == 'prepare.json':
        continue
    result = json.loads(f.read_text())
    for j in result['jobs']:
        if j['error']:
            raise RuntimeError(f'{f}: fio error {j["error"]}')
        r = j['read']
        rows.append({'case': j['jobname'], 'bytes_per_second': r['bw_bytes'],
                     'decimal_GB_per_second': r['bw_bytes'] / 1e9,
                     'IOPS': r['iops'], 'mean_completion_us': r['clat_ns']['mean'] / 1e3,
                     'p95_completion_us': r['clat_ns']['percentile']['95.000000'] / 1e3})
report = {'scope': 'fio on one filesystem, O_DIRECT, one job; not FissionDB query latency',
          'file_size_bytes': 8 * 1024**3, 'rows': rows}
(p / 'summary.json').write_text(json.dumps(report, indent=2) + '\n')
print(json.dumps(report, indent=2))
PY
