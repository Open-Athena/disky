#!/usr/bin/env bash
# Submit a one-shot GCP Batch job that runs `dt-cloud interval-store <build|add>` for cw on one machine, the
# store and the scans' `path` sorts both on R2 (specs/interval-store.md §2.8): the base generation over every
# scan so far (`build`, once), or a catch-up `add`. The scan job (`cw-run.sh` 4c') appends each later scan
# itself; this is for the base, and for sizing (the summary prints per-stage seconds, work-disk and RSS peaks).
#
#   job/cw-interval-submit.sh build             # the base generation $INTERVAL_STORE_GEN over every scan
#   job/cw-interval-submit.sh build -t <scan>   # … through one scan (extra args go to the command)
#   job/cw-interval-submit.sh add               # append every scan after the generation's newest
#   job/cw-interval-submit.sh verify -s A,B,…   # parity against the per-scan path store at those scans (the base's)
#   TO_GEN=<new> job/cw-interval-submit.sh backfill-churn [-j N]  # $INTERVAL_STORE_GEN (base + runs) folded into a new
#                                               # generation carrying churn; then verify, `interval-store current -s <new>`
#   TASKS=8 job/cw-interval-submit.sh verify -s A,B,…  # … split over 8 Batch tasks (each its share of the scans)
#   DRY=1 job/cw-interval-submit.sh build       # print the body only
#   STORE=gs://<scratch>/races/<arm> SEED_GEN=<gen> SEED_RUNS=1 INTERVAL_STORE_GEN=<gen> MACHINE=n2-highmem-8 MEM=40GB \
#     DISK_TYPE=local-ssd DISK_GB=375 job/cw-interval-submit.sh add -j 2
#                                               # a race of `add`'s compaction: <gen> as it stood (base + runs) copied to a
#                                               # scratch store, compacted there (that store's CURRENT moves, the live one's never)
#   STORE=r2://oa-cw-s3-usage-index/races/<name> SEED_GEN=<gen> SEED_RUNS=1 INTERVAL_STORE_GEN=<gen> MACHINE=n2-highmem-8 MEM=40GB \
#     DISK_TYPE=local-ssd DISK_GB=375 job/cw-interval-submit.sh add -J /app/job/interval-compact.json
#                                               # a rehearsal of the scan step's compaction job: `add -J` submits it on
#                                               # this job's image (`INTERVAL_STORE_IMAGE`) against the scratch R2 prefix
#   IMAGE=<image> INTERVAL_STORE_GEN=<gen> ROUNDS=3 MACHINE=n2-highmem-8 MEM=40GB DISK_TYPE=local-ssd DISK_GB=375 \
#     job/cw-interval-submit.sh mirror           # a race of the store's read alone (what `add` mirrors of <gen>), ROUNDS
#                                               # times into fresh dirs; the same driver on any image (`interval-store
#                                               # mirror`'s body), so two images side by side compare the copy path only
#
# Same image, SA and R2 secrets as the scan job (cw-batch-submit.sh); R2 through `job/r2-profile.sh`. Never
# over a generation: `build` refuses an existing one. Standard (not spot) VM: a build has no resume.
set -euo pipefail

if [ $# -eq 0 ]; then echo "usage: $0 build|add|verify|backfill-churn|mirror [args…]" >&2; exit 2; fi
CMD=$1; shift
case $CMD in build|add|verify|backfill-churn|mirror) ;; *) echo "$0: build, add, verify, backfill-churn or mirror, not $CMD" >&2; exit 2 ;; esac
if [ "$CMD" = backfill-churn ] && [ -z "${TO_GEN:-}" ]; then echo "$0 backfill-churn: set TO_GEN (the new generation)" >&2; exit 2; fi

PROJECT=oa-internal-450019
REGION=us-east1
SA=cw-s3-job@$PROJECT.iam.gserviceaccount.com
IMAGE=${IMAGE:-us-central1-docker.pkg.dev/$PROJECT/cw-s3-usage/scan:latest}
R2_BUCKET=${R2_BUCKET:-oa-cw-s3-usage-index}
GEN=${INTERVAL_STORE_GEN:-2026-10-14cw}
MACHINE=${MACHINE:-n2-highmem-16}
MEM=${MEM:-100GB}
DISK_GB=${DISK_GB:-1000}
DISK_TYPE=${DISK_TYPE:-pd-ssd}  # `local-ssd` as the scan's interval step stages (DISK_GB a multiple of 375)
JOB_ID=${JOB_ID:-cw-iv-$CMD-$(date -u +%Y%m%d-%H%M%S)}
STORE=${STORE:-}
SEED_GEN=${SEED_GEN:-}
SEED_RUNS=${SEED_RUNS:-}  # with SEED_GEN: its runs and manifests too (`iv-seed.py -r`)
TASKS=${TASKS:-1}
ROUNDS=${ROUNDS:-3}  # mirror: reads, each into a fresh dir

TO_GEN=${TO_GEN:-}

export PROJECT SA IMAGE R2_BUCKET GEN MACHINE MEM DISK_GB DISK_TYPE CMD STORE SEED_GEN SEED_RUNS TASKS TO_GEN ROUNDS
body=$(python3 - "$@" <<'EOF'
import json, os, shlex, sys
extra = " ".join(shlex.quote(a) for a in sys.argv[1:])
CMD, GEN = os.environ["CMD"], os.environ["GEN"]
STORE, SEED = os.environ["STORE"], os.environ["SEED_GEN"]
out = shlex.quote(STORE) if STORE else '"$R2_ARCHIVE"'
if CMD == "verify":  # every case's lines + summary land in /stage/verify (and the generation's verify/ on R2); the summary is printed
    # each task its share of the sampled scans (`-i` defaults to $BATCH_TASK_INDEX); each scan's marker lands in the generation's verify/
    run = f'dt-cloud interval-store verify -b "$R2_ARCHIVE" -g {GEN} -n {os.environ["TASKS"]} -T /stage/tmp -o /stage {extra}\n'
elif CMD == "mirror":  # reads only: nothing is written to the store
    read = ("python -c 'import sys; from pathlib import Path; from disky_cloud import interval_compact as ic, interval_local as il, static_local as sl; "
            "from disky_cloud.blobstore import Store; s = Store(sys.argv[1]); g = ic.resolve_gen(s, sys.argv[2]); p = f\"{il.PREFIX}/{g}\"; "
            "print(sl.read_gen(s, None, p, Path(sys.argv[3]) / \"store\" / p, il.reads, label=f\"mirror {g}: read\")[0])'")
    run = "".join(f"{read} {out} {GEN} /stage/m{i} && rm -rf /stage/m{i}\n" for i in range(1, int(os.environ["ROUNDS"]) + 1))
elif CMD == "backfill-churn":  # GEN's source and CURRENT.json stay as they are
    run = (f'dt-cloud interval-store backfill-churn -g {GEN} -O {shlex.quote(os.environ["TO_GEN"])} -o {out} -w /stage/iv'
           f' -M {os.environ["MEM"]} -p "$(nproc)" {extra}\n')
else:
    run = (f"dt-cloud interval-store {CMD} -g {GEN} -L 'cw-l2/{{id}}/index/{{gen}}/path-index.parquet'"
           f' -s "$R2_ARCHIVE" -o {out} -w /stage/iv -M {os.environ["MEM"]} -p "$(nproc)" {extra}\n')
if SEED:  # a store at the base's scans, which `add` re-appends from: the generation's base files (+ runs: SEED_RUNS)
    seed_runs = " -r" if os.environ["SEED_RUNS"] else ""
    run = f'python job/iv-seed.py{seed_runs} "$R2_ARCHIVE" {out} {shlex.quote(SEED)}\n' + run
cmd = (
    "set -euo pipefail\n"
    ". job/r2-profile.sh\n"
    'test -n "${R2_ARCHIVE:-}" || { echo "no R2 env" >&2; exit 2; }\n'
    "set -x\n"
    + run
    + "echo INTERVAL-STORE-DONE"
)
P = os.environ["PROJECT"]
print(json.dumps({
    "taskGroups": [{
        "taskCount": int(os.environ["TASKS"]) if CMD == "verify" else 1,
        "parallelism": int(os.environ["TASKS"]) if CMD == "verify" else 1,
        "taskSpec": {
            "runnables": [{"container": {"imageUri": os.environ["IMAGE"], "entrypoint": "bash", "commands": ["-c", cmd],
                                         "volumes": ["/mnt/disks/stage:/stage:rw"]}}],
            "volumes": [{"deviceName": "stage", "mountPath": "/mnt/disks/stage"}],
            "maxRetryCount": 0,
            "maxRunDuration": "21600s",
            "environment": {
                "variables": {"R2_BUCKET": os.environ["R2_BUCKET"], "AWS_DEFAULT_REGION": "auto", "AWS_EC2_METADATA_DISABLED": "true",
                              "DISKY_LABELS": "app=disky,deployment=cw",
                              # a job `add -J` submits runs this job's image, not its profile's (`interval_compact_job.IMAGE_ENV`)
                              "INTERVAL_STORE_IMAGE": os.environ["IMAGE"]},
                "secretVariables": {
                    "R2_ENDPOINT": f"projects/{P}/secrets/cw-s3-r2-endpoint/versions/latest",
                    "R2_ACCESS_KEY_ID": f"projects/{P}/secrets/cw-s3-isolated-r2-access-key-id/versions/latest",
                    "R2_SECRET_ACCESS_KEY": f"projects/{P}/secrets/cw-s3-isolated-r2-secret-access-key/versions/latest",
                },
            },
        },
    }],
    "allocationPolicy": {
        "instances": [{"policy": {
            "machineType": os.environ["MACHINE"], "provisioningModel": "STANDARD",
            "bootDisk": {"type": "pd-balanced", "sizeGb": "50"},
            "disks": [{"newDisk": {"type": os.environ["DISK_TYPE"], "sizeGb": os.environ["DISK_GB"]}, "deviceName": "stage"}],
        }}],
        "serviceAccount": {"email": os.environ["SA"]},
    },
    "labels": {"app": "disky", "deployment": "cw", "component": "interval-store"},
    "logsPolicy": {"destination": "CLOUD_LOGGING"},
}, indent=1))
EOF
)

if [ -n "${DRY:-}" ]; then echo "$body"; exit 0; fi
# `-w`: a one-shot someone runs by hand and reads the end of (its log), not a pipeline step: nothing alerts on it
DISKY_LABELS=${DISKY_LABELS:-app=disky,deployment=cw} dt-cloud batch submit -c interval-store -p "$PROJECT" -L "$REGION" -w "$JOB_ID" - <<<"$body" >/dev/null
echo "submitted $JOB_ID ($CMD $GEN on $MACHINE)"
echo "  gcloud batch jobs describe $JOB_ID --project $PROJECT --location $REGION --format='value(status.state)'"
