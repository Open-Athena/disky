#!/usr/bin/env bash
# Submit a one-shot GCP Batch job for cw's age store (`dt-cloud age-store`, specs/cw-age-history.md). Neither mode passes
# `-r` / `-x`: the scans' own age pyramids are read, never retired.
#
#   job/cw-age-submit.sh bench          # size it off to the side: SCANS (default 11) newest scans, a build over 1, a build
#                                       # over SCANS-1, one append on this VM's size, and the same append at a post task's (4
#                                       # threads, 16 GB). Pyramids copied to the VM's local SSD; nothing leaves the VM
#   job/cw-age-submit.sh build          # the first build, to OUT on R2: a base over the CHUNK (default 20) oldest scans, then
#                                       # CHUNK more at a time through the newest (or THROUGH), each chunk verified cell for
#                                       # cell and published before the next. A resubmit carries on after the last one
#                                       # published
#   DRY=1 job/cw-age-submit.sh <mode>   # print the body only
#
# The log's `AGE-BENCH` / `AGE-BUILD` lines carry each run's wall seconds, peak RSS and resulting store size (bench: peak
# work disk too); each run's own JSON line its verified cells.
set -euo pipefail

case "${1:-}" in bench|build) ;; *) echo "usage: $0 bench|build" >&2; exit 2;; esac
[ $# -eq 1 ] || { echo "usage: $0 bench|build" >&2; exit 2; }
export MODE=$1

PROJECT=oa-internal-450019
REGION=us-east1
export PROJECT SA=cw-s3-job@$PROJECT.iam.gserviceaccount.com
export IMAGE=${IMAGE:-us-central1-docker.pkg.dev/$PROJECT/cw-s3-usage/scan:latest}
export DATA_BUCKET=oa-cw-s3-usage-data MACHINE=${MACHINE:-n2-highmem-8} MEM=${MEM:-40GB} THREADS=${THREADS:-8} DISK_GB=${DISK_GB:-375} SCANS=${SCANS:-11}
export OUT=${OUT:-r2://oa-cw-s3-usage-index/history/primary-age} GEN=${GEN:-2026-12-11cw-age} CHUNK=${CHUNK:-20} THROUGH=${THROUGH:-}
JOB_ID=${JOB_ID:-cw-age-$MODE-$(date -u +%Y%m%d-%H%M%S)}

body=$(python3 - <<'EOF'
import json, os
bench = r'''set -euo pipefail
python - "$SCANS" <<'PY'
import re, sys
from collections import defaultdict
from pathlib import Path
from disky_cloud.age_store import BINS
from disky_cloud.blobstore import Store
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
'''
build = r'''set -euo pipefail
export DISKY_R2_ENDPOINT_URL="$R2_ENDPOINT" AWS_ACCESS_KEY_ID="$R2_ACCESS_KEY_ID" AWS_SECRET_ACCESS_KEY="$R2_SECRET_ACCESS_KEY"
L='cw-l2/{id}/index/{gen}/age-pyramid-1h.parquet'
python - "$L" > /stage/chunks.txt <<'PY'
import os, sys
from disky_cloud import static_names as sn
from disky_cloud.age_store import covered
from disky_cloud.blobstore import Store
keys = Store("gs://__DATA__").listing("cw-l2")
ids = [s["id"] for s in sn.pick_scans(((k, {"size": n}) for k, n in keys.items()), [sys.argv[1]], through=os.environ["THROUGH"] or None)]
done, n = max(covered(os.environ["OUT"]), default=""), int(os.environ["CHUNK"])
left = [i for i in ids if i > done]
print(f"AGE-BUILD input scans={len(ids)} held_through={done or None} left={len(left)}", file=sys.stderr)
print("\n".join(left[min(i + n, len(left)) - 1] for i in range(0, len(left), n)))
PY
mapfile -t T < <(grep . /stage/chunks.txt || true); n=${#T[@]}
for i in "${!T[@]}"; do
  t=${T[i]}
  rm -rf /stage/work; mkdir -p /stage/work; t0=$(date +%s)
  /usr/bin/time -f '%M' -o /stage/rss dt-cloud age-store -g "$GEN" -L "$L" -s gs://__DATA__ -o "$OUT" -w /stage/work -t "$t" \
    -p "$THREADS" -M "$MEM" -D
  t1=$(date +%s)
  size=$(python -c 'import sys; from disky_cloud.blobstore import Store; v = Store(sys.argv[1]).listing("interval-store").values(); print(f"store_mb={sum(v) >> 20} objects={len(v)}")' "$OUT")
  echo "AGE-BUILD chunk=$((i + 1))/$n through=$t wall_s=$((t1 - t0)) rss_mb=$(( $(tail -1 /stage/rss) / 1024 )) $size"
done
echo AGE-BUILD-DONE
'''
E = os.environ
cmd = {"bench": bench, "build": build}[E["MODE"]].replace("__DATA__", E["DATA_BUCKET"])
variables = {"DISKY_LABELS": "app=disky,deployment=cw", "THREADS": E["THREADS"], "MEM": E["MEM"], "TMPDIR": "/stage"}
environment = {"variables": {**variables, "SCANS": E["SCANS"]}}
if E["MODE"] == "build":
    # job/profiles/cw.yml's R2 secrets
    secret = lambda name: f"projects/{E['PROJECT']}/secrets/{name}/versions/latest"
    environment = {"variables": {**variables, "OUT": E["OUT"], "GEN": E["GEN"], "CHUNK": E["CHUNK"], "THROUGH": E["THROUGH"]},
                   "secretVariables": {"R2_ENDPOINT": secret("cw-s3-r2-endpoint"), "R2_ACCESS_KEY_ID": secret("cw-s3-isolated-r2-access-key-id"),
                                       "R2_SECRET_ACCESS_KEY": secret("cw-s3-isolated-r2-secret-access-key")}}
print(json.dumps({
    "taskGroups": [{"taskCount": 1, "taskSpec": {
        "runnables": [{"container": {"imageUri": E["IMAGE"], "entrypoint": "bash", "commands": ["-c", cmd], "volumes": ["/mnt/disks/stage:/stage:rw"]}}],
        "volumes": [{"deviceName": "stage", "mountPath": "/mnt/disks/stage"}],
        "maxRetryCount": 0, "maxRunDuration": {"bench": "10800s", "build": "86400s"}[E["MODE"]],
        "environment": environment,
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
echo "submitted $JOB_ID ($MODE on $MACHINE)"
echo "  gcloud batch jobs describe $JOB_ID --project $PROJECT --location $REGION --format='value(status.state)'"
