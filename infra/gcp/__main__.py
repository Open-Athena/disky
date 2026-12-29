"""cw-s3's GCP stack: the CoreWeave scan jobs' account, secrets, crons and grants.

Thin wiring over `gcp_jobs.py` (the shared components, from `cloud`). Each cron's
Batch spec comes from this branch's own `job/*-submit.sh` under `PIN=1 DRY=1`.

The jobs run as their own account, `cw-s3-job`, and the site's sweep console
dispatches them as `cw-s3-dispatch` (its key is the Pages secret `GCP_SA_KEY`;
keys stay out of state); this stack creates both. The secrets and crons predate
them and are adopted. `legacyJobAccess` bridges the cutover: gcs's
`gcs-usage-job` keeps the cw secrets, and gcs's `gcs-usage-dispatch` (the key
cw-s3's Pages has now) may act as `cw-s3-job`. Adopt with it on; once the Pages
key is `cw-s3-dispatch`'s and a cron run is good, turn it off and `up`.

CI and agents run `pulumi preview` only; `up` is a human's call.
"""

from pathlib import Path

import pulumi
import pulumi_gcp as gcp
import yaml

from gcp_jobs import Adopt, BatchCron, BatchEvents, BatchSubmitCron, JobAccount, Secrets, SiteDispatcher, cost_labels, grant_bucket, grant_secret, labeled_provider
from cw_isolation import prepare_credentials, prepare_isolation
from task_logs import TaskLogBucket, TaskLogView

cfg = pulumi.Config()
gcp_cfg = pulumi.Config("gcp")
project = gcp_cfg.require("project")
region = gcp_cfg.require("region")
adopt = Adopt(cfg.get_bool("adopting") or False)
job_dir = Path(__file__).resolve().parents[2] / "job"
retain_shared_access = cfg.get_bool("retainSharedAccess")
if retain_shared_access is None:
    retain_shared_access = True
if not retain_shared_access and not cfg.get_bool("prepareIsolation"):
    raise ValueError("retainSharedAccess=false requires the isolated foundation")

STACK = "cw"
if pulumi.get_stack() != STACK:
    raise ValueError(f"this branch's gcp/ manages only the {STACK!r} stack, not {pulumi.get_stack()!r}")

# Cost attribution (specs/cost-labels.md): `$DISKY_LABELS` (app=disky,deployment=cw, from the
# shell's `.envrc`) becomes every labelable resource's default labels.
labeled_provider("cw-s3-labeled", project=project, region=region, labels=cost_labels())

dispatch = JobAccount(
    "cw-s3-dispatch",
    project=project,
    account_id="cw-s3-dispatch",
    display_name="cw-s3 sweep dispatch",
    description="Submits sweep-executor Batch jobs from the cw-s3 sweep console; Batch-submit + actAs cw-s3-job only",
    roles=[],
    acts_as_self=False,
    adopt=adopt,
)
job = JobAccount(
    "cw-s3-job",
    project=project,
    account_id="cw-s3-job",
    display_name="cw-s3 CoreWeave scan jobs",
    roles=[
        *(["roles/artifactregistry.reader"] if retain_shared_access else []),
        "roles/batch.agentReporter",
        "roles/batch.jobsEditor",
        "roles/logging.logWriter",
        # `gcp-cost` (`dt-cloud cost`): the buckets' `total_bytes` from Cloud Monitoring
        "roles/monitoring.viewer",
        # the billing export's queries (the job's billed cost per run, specs/scan-cost-by-stage.md): run as this account
        "roles/bigquery.jobUser",
    ],
    adopt=adopt,
)
# cw's image builds (`job/build.json` `cloudbuild.service_account`): Cloud Build runs as this account, not the project's
# default compute account. It writes logs; `prepare_isolation` lets it push to the `cw-s3-usage` repository and read
# the build sources staged under the scratch bucket's `builds/source/`. Nothing else: no data, no secrets, no Batch.
builder = JobAccount(
    "cw-s3-builder",
    project=project,
    account_id="cw-s3-builder",
    display_name="cw image builder",
    description="Builds only cw's scan images from sources staged in its scratch bucket",
    roles=["roles/logging.logWriter"],
    acts_as_self=False,
    adopt=Adopt(False),
)
# The billing export's rows (`billing_export`, the billing account's Cloud Billing export): read-only on that one dataset.
# It holds every project's lines on the billing account; the job's queries select `labels.deployment = cw`.
gcp.bigquery.DatasetIamMember(
    "cw-s3-job-billing-export-reader",
    project=project,
    dataset_id="billing_export",
    role="roles/bigquery.dataViewer",
    member=job.member,
)
# What the site (`GCP_SA_KEY` = `cw-s3-dispatch`) may start: `/admin/slack`'s digest re-apply and the sweep console, whose
# results it reads anywhere in the data bucket (`sweep_reads`). The grants predate the component: aliased, not replaced.
URN = f"urn:pulumi:{STACK}::{pulumi.get_project()}::"
site_dispatch = SiteDispatcher(
    "cw-s3-dispatch",
    project=project,
    account=dispatch,
    job=job,
    data_bucket="oa-cw-s3-usage-data",
    reapply=True,
    sweeps=True,
    sweep_reads=True,
    aliases={
        "jobs": [URN + "disky:gcp:JobAccount$gcp:projects/iAMMember:IAMMember::cw-s3-dispatch-batch.jobsEditor"],
        "act": [URN + "disky:gcp:JobAccount$gcp:serviceaccount/iAMMember:IAMMember::cw-s3-job-actor-cw-s3-dispatch"],
        "sweep-create": [URN + "gcp:storage/bucketIAMMember:BucketIAMMember::cw-isolation-data-dispatch-creator"],
        "sweep-read": [URN + "gcp:storage/bucketIAMMember:BucketIAMMember::cw-isolation-data-dispatch-reader"],
    },
)

# cw's own Batch task logs (specs/per-deployment-task-logs.md): every cw job's, by its `deployment` label, kept a year
# beside `_Default`'s 30 days; the job account reads them (its helpers') through the view, `$DT_TASK_LOG_VIEW` in the
# submitters (`job/cw-batch-submit.sh`, `job/static-names.env`)
task_log_bucket = TaskLogBucket("cw-task-logs", project=project, location="global", bucket_id="cw-task-logs", retention_days=365,
                                deployment="cw")
task_log_view = TaskLogView("cw-task-log-view", project=project, location="global", bucket="cw-task-logs", view_id="cw",
                            deployment="cw", reader=job.member, opts=pulumi.ResourceOptions(depends_on=[task_log_bucket]))
pulumi.export("task_log_view", task_log_view.path)

CW_SECRETS = [
    "cw-s3-access-key-id",
    "cw-s3-secret-access-key",
    "cw-s3-slack-bot-token",
    "cw-s3-job-grant",
    "cw-s3-r2-access-key-id",
    "cw-s3-r2-secret-access-key",
    "cw-s3-r2-endpoint",
    "cw-s3-slack-search-token",
    # the `quota-check` step's `COREWEAVE_API_TOKEN` (`cwobject_quota_info`, each zone's quota as CoreWeave states it;
    # #113). For now a token Ryan made as himself, so it carries all his CoreWeave rights, not just the read the step
    # needs (Ryan's call, 2026-12-09: the simplest route now, with this note to revisit it). Revisit: a dedicated
    # CoreWeave principal granted only Observability Viewer (an Access Policy), its token here instead, then revoke
    # Ryan's.
    "cw-s3-coreweave-api-token",
]
secrets = Secrets(
    "cw-secrets",
    project=project,
    secrets={sid: None for sid in CW_SECRETS},
    accessor=job.member,
    accessor_email=job.email_literal,
    adopt=adopt,
    existing=True,
    grants_existing=False,
    grant_only=None if retain_shared_access else set(CW_SECRETS) - {"cw-s3-r2-access-key-id", "cw-s3-r2-secret-access-key"},
)
shared_ready = []
if retain_shared_access:
    shared_ready.append(grant_secret("cf-pages-token-cw-accessor", project=project, secret_id="cf-pages-token", member=job.member, member_email=job.email_literal, adopt=adopt))

legacy = "gcs-usage-job@" + f"{project}.iam.gserviceaccount.com"
legacy_dispatch = "gcs-usage-dispatch@" + f"{project}.iam.gserviceaccount.com"
if cfg.get_bool("legacyJobAccess"):
    for sid in CW_SECRETS:
        grant_secret(f"{sid}-legacy-accessor", project=project, secret_id=sid, member=f"serviceAccount:{legacy}", member_email=legacy, adopt=adopt, existing=True)
    gcp.serviceaccount.IAMMember(
        "cw-s3-job-legacy-dispatch",
        service_account_id=job.account.name,
        role="roles/iam.serviceAccountUser",
        member=f"serviceAccount:{legacy_dispatch}",
    )

if retain_shared_access:
    for bucket in ("oa-gcs-usage-dvx", "oa-gcs-usage-scratch"):
        shared_ready.append(grant_bucket(f"{bucket}-cw-job", bucket=bucket, role="roles/storage.objectAdmin", member=job.member, member_email=job.email_literal, adopt=adopt))

# Additive isolation resources precede a later, explicitly reviewed cron cutover.
isolation_ready = []
if cfg.get_bool("prepareIsolation"):
    isolation_ready.extend(prepare_isolation(project, job.member, builder.member))
    isolation_ready.extend(prepare_credentials(project, job.member))

ready = [job, site_dispatch, secrets, *shared_ready, *isolation_ready]
# The scan head's Batch state changes → `dt-cloud batch-events serve` (`BatchEvents`): a head that ended without
# recording it (cancelled from /scans, a lost VM) is marked failed and the run thread in #cw-admin converged as it
# happens, not at the next scan. Runs as the job account, with the scan profile's D1 and the head's CF + Slack secrets
# (the site token by name, `nominal.site_token_secret`); the scan spec (below, `notify`) names the topic. Re-pointed at
# `:latest` on each promote (job/build.json `repoint`). The site's plan-sweep runs, undos and purges publish there too
# (`BATCH_EVENTS_TOPIC` in site/wrangler.toml): their end reads `/api/plan-sweep/jobs` on one of `SITE_ORIGINS` with
# `SITE_TOKEN` (the job grant), the service's own, never a token or host the job names (`batch_events.site_refresh`).
scan_env = yaml.safe_load((job_dir / "profiles" / "cw.yml").read_text())["env"]
events = BatchEvents(
    "cw-scan-events",
    project=project,
    region=region,
    image=f"{region}-docker.pkg.dev/{project}/cw-s3-usage/scan:latest",
    command=["dt-cloud", "batch-events", "serve"],
    run_as=job.email_literal,
    account_id="cw-scan-events-push",
    env={**{k: scan_env[k] for k in ("SCAN_RUNS_PROFILE", "D1_DB_ID", "CLOUDFLARE_ACCOUNT_ID")},
         "SITE_ORIGINS": "https://cw.oa.dev,https://dev.cw.oa.dev"},
    secret_env={"CLOUDFLARE_API_TOKEN": "cw-s3-cf-pages-token", "SLACK_BOT_TOKEN": "cw-s3-slack-bot-token", "SITE_TOKEN": "cw-s3-job-grant"},
    opts=pulumi.ResourceOptions(depends_on=ready),
)
pulumi.export("scan_events_topic", events.topic_path)
# The 6-hourly scan: Cloud Scheduler → the Cloud Run job `cw-usage-snapshot-submit` → `job/cw-scan-submit.sh`, which
# submits `job/cw-batch-submit.sh`'s PIN spec as `cw-usage-snapshot-YYYYMMDD-HH` (a 409 for that name = already
# submitted), retries transient failures for 30 min, and posts to #cw-s3-admin if it still can't. Scheduler posting the
# spec to Batch itself (`BatchCron`) can do neither: one POST, no job id, so a 5xx is a silently missed scan and a retry
# a possible second one. The trigger keeps its name, adopted from its `BatchCron` (`cron_aliases`) and updated in place.
# "Run a scan" on /scans runs the same job as the site's dispatch account (`/api/scan-runs/dispatch`, `GCP_SA_KEY`),
# overriding only `DT_TRIGGER` (`manual`: the script names the job for the second and records the scan as manual) and
# `DT_TRIGGER_BY` (who started it, `scan_runs.trigger_by`).
SCAN = "cw-usage-snapshot"
scan = BatchSubmitCron(
    SCAN,
    project=project,
    region=region,
    job=f"{SCAN}-submit",
    trigger=SCAN,
    schedule="0 */6 * * *",
    submitter=job_dir / "cw-batch-submit.sh",
    script=job_dir / "cw-scan-submit.sh",
    sa_email=job.email_literal,
    image=f"{region}-docker.pkg.dev/{project}/cw-s3-usage/scan:latest",
    env={"SLACK_ALERT_CHANNEL": "C0C53CPM886"},  # #cw-s3-admin
    secret_env={"SLACK_BOT_TOKEN": "cw-s3-slack-bot-token"},
    overridable=["DT_TRIGGER", "DT_TRIGGER_BY"],
    dispatchers={"cw-s3-dispatch": dispatch.member},
    notify=[events.topic_path],
    labels={"component": "scan-submit"},
    description="The 6-hourly scan: runs the submitter job, which names the slot's Batch job, retries, and alerts",
    cron_aliases=[f"urn:pulumi:{STACK}::{pulumi.get_project()}::disky:gcp:BatchCron$gcp:cloudscheduler/job:Job::{SCAN}"],
    adopt=adopt,
    opts=pulumi.ResourceOptions(depends_on=ready),
)
meta = BatchCron(
    "cw-meta-snapshot",
    project=project,
    region=region,
    schedule="0 9 * * *",
    submitter=job_dir / "cw-meta-submit.sh",
    sa_email=job.email,
    notify=[events.topic_path],
    description="Daily meta self-scan (job/cw-meta-submit.sh PIN=1 DRY=1 body) -> cw.oa.dev/meta",
    adopt=adopt,
    existing=True,
    depends_on=ready,
)

# The static name index's hourly catch-up (specs/static-backlog-pipeline.md step 7): `runs add -c -l -B` through the
# newest published scan, so search follows the scans on its own rather than on their cadence, and a catch-up that
# failed or a head that died is picked up within the hour. It reads only the data bucket, no CoreWeave key, so it runs
# while `cw-usage-snapshot` stays paused. Nothing pending, or the store's lease held, it ends in about a minute. Batch
# in us-east1, beside the data bucket, as `cw-static-submit.sh` submits it by hand.
ensure = BatchCron(
    "cw-static-names-ensure",
    project=project,
    region="us-east1",
    schedule="23 * * * *",
    submitter=job_dir / "cw-static-ensure-submit.sh",
    sa_email=job.email,
    notify=[events.topic_path],
    description="Hourly static-names catch-up (job/cw-static-ensure-submit.sh PIN=1 DRY=1 body): runs add -c -l -B",
    adopt=adopt,
    depends_on=ready,
)

pulumi.export("job_account", job.email)
pulumi.export("crons", [scan.cron.name, meta.job.name, ensure.job.name])
