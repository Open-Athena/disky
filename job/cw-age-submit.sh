#!/usr/bin/env bash
# Submit a one-shot GCP Batch job that sizes cw's age store (`dt-cloud age-store`, specs/cw-age-history.md) before any
# scan runs it. Nothing leaves the VM: the newest scans' age pyramids are copied from the data bucket to its local SSD,
# and the histories are built there, with no `-r` / `-x` (nothing is ever retired).
#
#   job/cw-age-submit.sh bench          # SCANS (default 11) newest scans: a build over 1, a build over SCANS-1, one append
#                                       # on this VM's size, and the same append at a post task's (4 threads, 16 GB)
#   DRY=1 job/cw-age-submit.sh bench    # print the body only
#
# The log's `AGE-BENCH` lines carry each run's wall seconds, peak RSS, peak work disk and resulting store size; each run's
# own JSON line its verified cells. One-scan and many-scan builds together give a full build's per-scan cost.
set -euo pipefail

if [ "${1:-}" != bench ] || [ $# -ne 1 ]; then echo "usage: $0 bench" >&2; exit 2; fi

PROJECT=oa-internal-450019
REGION=us-east1
export PROJECT SA=cw-s3-job@$PROJECT.iam.gserviceaccount.com
export IMAGE=${IMAGE:-us-central1-docker.pkg.dev/$PROJECT/cw-s3-usage/scan:latest}
export DATA_BUCKET=oa-cw-s3-usage-data MACHINE=${MACHINE:-n2-highmem-8} MEM=${MEM:-40GB} THREADS=${THREADS:-8} DISK_GB=${DISK_GB:-375} SCANS=${SCANS:-11}
JOB_ID=${JOB_ID:-cw-age-bench-$(date -u +%Y%m%d-%H%M%S)}

body=$(python3 - <<'EOF'
import json, os
cmd = r'''set -euo pipefail
python - "$SCANS" <<'PY'
import re, sys
from collections import defaultdict
from pathlib import Path
from dt_cloud.age_store import BINS
from dt_cloud.blobstore import Store
src, gens = Store("gs://__DATA__"), defaultdict(set)
for k in src.listing("cw-l2"):
    if m := re.fullmatch(r"cw-l2/([^/]+)/index/([^/]+)/age-pyramid-(\w+)\.parquet", k):
        gens[m[1], m[2]].add(m[3])
newest = {s: g for s, g in sorted(gens) if gens[s, g] >= set(BINS)}  # each scan's last complete generation
pick = sorted(newest)[-int(sys.argv[1]):]
for s in pick:
    for b in BINS:
        key = f"cw-l2/{s}/index/{newest[s]}/age-pyramid-{b}.parquet"
        (Path("/stage/src") / key).parent.mkdir(parents=True, exist_ok=True)
        src.get(key, Path("/stage/src") / key)
Path("/stage/scans.txt").write_text("\n".join(pick) + "\n")
PY
mapfile -t S < /stage/scans.txt; n=${#S[@]}
run() {  # run <label> <store> <through> <threads> <mem>
  local w=/stage/work-$1 t0; rm -rf "$w"; mkdir -p "$w"; : > /stage/peak
  ( while sleep 2; do du -sm "$w" 2>/dev/null | cut -f1 >> /stage/peak; done ) & local mon=$!
  t0=$(date +%s)
  /usr/bin/time -f '%M' -o /stage/rss dt-cloud age-store -g "bench" -L 'cw-l2/{id}/index/{gen}/age-pyramid-1h.parquet' \
    -s /stage/src -o "$2" -w "$w" -t "$3" -p "$4" -M "$5" -D
  local rc=$? t1; t1=$(date +%s); kill $mon 2>/dev/null || true; wait $mon 2>/dev/null || true
  echo "AGE-BENCH $1 rc=$rc through=$3 threads=$4 mem=$5 wall_s=$((t1 - t0)) rss_mb=$(( $(tail -1 /stage/rss) / 1024 )) work_mb=$(sort -n /stage/peak | tail -1) store_mb=$(du -sm "$2" | cut -f1)"
  rm -rf "$w"
}
echo "AGE-BENCH input scans=$n first=${S[0]} last=${S[n-1]} src_mb=$(du -sm /stage/src | cut -f1) cpus=$(nproc)"
run build-1 /stage/h1 "${S[0]}" "$THREADS" "$MEM"
run "build-$((n-1))" /stage/hn "${S[n-2]}" "$THREADS" "$MEM"
cp -a /stage/hn /stage/hp
run append /stage/hn "${S[n-1]}" "$THREADS" "$MEM"
run append-post /stage/hp "${S[n-1]}" 4 16GB
echo AGE-BENCH-DONE
'''.replace("__DATA__", os.environ["DATA_BUCKET"])
E = os.environ
print(json.dumps({
    "taskGroups": [{"taskCount": 1, "taskSpec": {
        "runnables": [{"container": {"imageUri": E["IMAGE"], "entrypoint": "bash", "commands": ["-c", cmd], "volumes": ["/mnt/disks/stage:/stage:rw"]}}],
        "volumes": [{"deviceName": "stage", "mountPath": "/mnt/disks/stage"}],
        "maxRetryCount": 0, "maxRunDuration": "10800s",
        "environment": {"variables": {"DISKY_LABELS": "app=disky,deployment=cw", "SCANS": E["SCANS"], "THREADS": E["THREADS"], "MEM": E["MEM"], "TMPDIR": "/stage"}},
    }}],
    "allocationPolicy": {
        "instances": [{"policy": {"machineType": E["MACHINE"], "provisioningModel": "STANDARD", "bootDisk": {"type": "pd-balanced", "sizeGb": "50"},
                                  "disks": [{"newDisk": {"type": "local-ssd", "sizeGb": E["DISK_GB"]}, "deviceName": "stage"}]}}],
        "serviceAccount": {"email": E["SA"]},
    },
    "labels": {"app": "disky", "deployment": "cw", "component": "interval-store"},
    "logsPolicy": {"destination": "CLOUD_LOGGING"},
}, indent=1))
EOF
)
if [ -n "${DRY:-}" ]; then echo "$body"; exit 0; fi
DISKY_LABELS=${DISKY_LABELS:-app=disky,deployment=cw} dt-cloud batch submit -c interval-store -p "$PROJECT" -L "$REGION" -b "$DATA_BUCKET" -w "$JOB_ID" - <<<"$body" >/dev/null
echo "submitted $JOB_ID (bench, $SCANS scans on $MACHINE)"
echo "  gcloud batch jobs describe $JOB_ID --project $PROJECT --location $REGION --format='value(status.state)'"
