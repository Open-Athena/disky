#!/usr/bin/env bash
# Submit a one-shot GCP Batch job that runs cw's static name index catch-up outside the scan pipeline:
# `dt-cloud static-names runs add -c SCAN` (every published scan still pending through SCAN, in scan-id order,
# then the due carries), the coordinator on a small STANDARD VM, each stage its own Batch job as in the scan's
# `static-names` step (job/static-names.json). For a backlog longer than the scan's 6 h `static_names` task
# (2026-10-22: 8 scans behind, anchors past 4 h each): skip `static-names` in cw.yml while this runs, since two
# coordinators must never append at once.
#
#   job/cw-static-submit.sh 2026-10-22T1202   # catch up through that scan
#   DRY=1 job/cw-static-submit.sh <scan>      # print the body only
#   NO_MERGE=1 job/cw-static-submit.sh <scan> # skip the due carries (`-M`): a level-5 compaction is hours, so it
#                                             # runs on its own after (`dt-cloud static-names runs merge`)
#   MERGE=1 job/cw-static-submit.sh            # no append: the newest manifest's due carries, then the due
#                                             # compaction (`dt-cloud static-names runs merge`)
#
# Same image and SA as the scan job (cw-batch-submit.sh).
set -euo pipefail

MERGE=${MERGE:-}
if [ -n "$MERGE" ]; then
  if [ $# -ne 0 ]; then echo "usage: MERGE=1 $0" >&2; exit 2; fi
  SCAN=
else
  if [ $# -ne 1 ]; then echo "usage: $0 SCAN_ID" >&2; exit 2; fi
  SCAN=$1
fi
PROJECT=oa-internal-450019
REGION=us-east1
SA=cw-s3-job@$PROJECT.iam.gserviceaccount.com
IMAGE=${IMAGE:-us-central1-docker.pkg.dev/$PROJECT/cw-s3-usage/scan:latest}
MACHINE=${MACHINE:-e2-standard-4}
KIND=catchup; [ -n "$MERGE" ] && KIND=merge
JOB_ID=${JOB_ID:-cw-sn-$KIND-$(date -u +%Y%m%d-%H%M%S)}

NO_MERGE=${NO_MERGE:-}
# its end goes to the scan job's Batch events (`batch-events serve`, `batch_events.COORDINATOR`): a failure alerts.
# Nothing waits on it (the scan's step submits it and moves on), so nothing else would see one (12-05: seven, unseen)
STATIC_PROFILE=$(dirname "$0")/static-names.json
export PROJECT SA IMAGE MACHINE SCAN NO_MERGE MERGE STATIC_PROFILE
body=$(python3 <<'EOF'
import json, os, shlex
cmd = (
    "set -euo pipefail\n"
    "export STATIC_NAMES_PROFILE=/app/job/static-names.json\n"
    "set -x\n"
    + ("dt-cloud static-names runs merge\n" if os.environ['MERGE'] else
       f"add() {{ dt-cloud static-names runs add -c {shlex.quote(os.environ['SCAN'])}{' -M' if os.environ['NO_MERGE'] else ''}; }}\n"
       "rc=0; add || rc=$?\n"
       # a retry can meet its own lost attempt's lease, live for up to `append_runner.COORD_TTL_S` (15 min): wait it out once
       'if [ "$rc" -eq 4 ] && [ "${BATCH_TASK_RETRY_ATTEMPT:-0}" -gt 0 ]; then sleep 960; rc=0; add || rc=$?; fi\n'
       # busy: another coordinator (a hand-run one, a scan's step) holds the lease, and it or a later run appends these scans
       'if [ "$rc" -eq 4 ]; then echo "static-names: another coordinator holds the lease; it appends these scans"; exit 0; fi\n'
       '[ "$rc" -eq 0 ] || exit "$rc"\n')
    + "echo STATIC-CATCHUP-DONE"
)
print(json.dumps({
    "taskGroups": [{
        "taskCount": 1, "parallelism": 1,
        "taskSpec": {
            "runnables": [{"container": {"imageUri": os.environ["IMAGE"], "entrypoint": "bash", "commands": ["-c", cmd]}}],
            # a lost VM or a stage's transient failure retries; the stages resume at the first missing output. Busy (4,
            # the merge's) and not-next (3) never do: the next scan's step or the scheduled catch-up gets those scans
            "maxRetryCount": 2,
            "lifecyclePolicies": [{"action": "FAIL_TASK", "actionCondition": {"exitCodes": [3, 4]}}],
            "maxRunDuration": f"{48 * 3600}s",
            # what its merge and compaction jobs need to record their runs on /scans (`maint_runs.PASS_ENV`;
            # `append_runner.record_env`): unset, every deferred fold ran unrecorded (11-22 .. 11-26)
            "environment": {"variables": {"DISKY_LABELS": "app=disky,deployment=cw", **{
                k: os.environ.get(k) or v for k, v in (
                    ("D1_DB_ID", "7f1e1326-b879-4ecd-8621-846621c24f36"),  # oa-cw-s3-usage-db (job/profiles/cw.yml)
                    ("CLOUDFLARE_ACCOUNT_ID", "74981a43be0de7712369306c7b19133d"),
                    ("SCAN_RUNS_PROFILE", "/app/job/scan-runs.json"))}}},
        },
    }],
    "allocationPolicy": {
        "instances": [{"policy": {"machineType": os.environ["MACHINE"], "provisioningModel": "STANDARD",
                                  "bootDisk": {"type": "pd-balanced", "sizeGb": "100"}}}],
        "serviceAccount": {"email": os.environ["SA"]},
    },
    "labels": {"app": "disky", "deployment": "cw", "component": "static-names", "stage": "coordinator", "events": "alert"},
    "logsPolicy": {"destination": "CLOUD_LOGGING"},
    "notifications": [{"pubsubTopic": json.load(open(os.environ["STATIC_PROFILE"]))["events_topic"],
                       "message": {"type": "JOB_STATE_CHANGED"}}],
}, indent=1))
EOF
)

if [ -n "${DRY:-}" ]; then echo "$body"; exit 0; fi
DISKY_LABELS=${DISKY_LABELS:-app=disky,deployment=cw} dt-cloud batch submit -c static-names -p "$PROJECT" -L "$REGION" "$JOB_ID" - <<<"$body" >/dev/null
if [ -n "$MERGE" ]; then echo "submitted $JOB_ID (static-names runs merge on $MACHINE)"
else echo "submitted $JOB_ID (static-names runs add -c $SCAN${NO_MERGE:+ -M} on $MACHINE)"; fi
echo "  gcloud batch jobs describe $JOB_ID --project $PROJECT --location $REGION --format='value(status.state)'"
