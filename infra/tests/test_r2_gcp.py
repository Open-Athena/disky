import sys
from json import dumps, loads
from pathlib import Path
from runpy import run_path

import pulumi
import pytest

INFRA = Path(__file__).resolve().parents[1]
PROJECT = "oa-internal-450019"
IMAGE = "us-west1-docker.pkg.dev/oa-internal-450019/oa-r2-usage/scan@sha256:" + "a" * 64
EVENTS_TOPIC = "projects/oa-internal-450019/topics/oa-r2-scan-events"


def sa(name: str) -> str:
    return f"{name}@{PROJECT}.iam.gserviceaccount.com"


class Mocks(pulumi.runtime.Mocks):
    def __init__(self) -> None:
        self.resources: dict[tuple[str, str], dict] = {}

    def new_resource(self, args: pulumi.runtime.MockResourceArgs):
        self.resources[(args.name, args.typ)] = args.inputs
        return f"{args.name}-id", {
            **args.inputs,
            "email": sa(args.inputs.get("accountId", "oa-r2-usage-job")),
            "name": args.inputs.get("name", args.name),
        }

    def call(self, args: pulumi.runtime.MockCallArgs):
        return {}


def run_program(config: dict[str, str]) -> dict[tuple[str, str], dict]:
    """Every registration the r2 GCP program makes under `config`, read once all of them have landed: `pulumi.runtime.test`
    returns only after the program's outstanding registrations, so no check runs before a late one (a grant) exists."""
    mocks = Mocks()

    @pulumi.runtime.test
    def program() -> None:
        pulumi.runtime.set_mocks(mocks, project="oa-r2-usage-gcp", stack="r2", preview=False)
        pulumi.runtime.set_all_config({"gcp:project": PROJECT, "gcp:region": "us-west1", "r2:scanImage": IMAGE, **config})
        sys.path.insert(0, str(INFRA / "gcp"))
        run_path(str(INFRA / "gcp/__main__.py"))

    program()
    return mocks.resources


def submitter(resources: dict[tuple[str, str], dict], name: str) -> tuple[dict, dict]:
    """A head's Cloud Run submitter job (`BatchSubmitCron`): its template and the Batch spec it submits (`BATCH_SPEC`)."""
    template = resources[(name, "gcp:cloudrunv2/job:Job")]["template"]["template"]
    envs = {env["name"]: env.get("value") for env in template["containers"][0]["envs"]}
    return template, loads(envs["BATCH_SPEC"])


def scheduled(resources: dict[tuple[str, str], dict]) -> list[tuple[str, str, str, str, str]]:
    """Each scheduler job: (resource, name, schedule, time zone, the Cloud Run job it runs)."""
    return sorted(
        (name, job["name"], job["schedule"], job["timeZone"], job["httpTarget"]["uri"])
        for (name, typ), job in resources.items() if typ == "gcp:cloudscheduler/job:Job"
    )


def run_uri(job: str) -> str:
    return f"https://us-west1-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/{PROJECT}/jobs/{job}:run"


SECRETS = [
    "oa-r2-cf-analytics-token", "oa-r2-cf-pages-token", "oa-r2-d1-token", "oa-r2-fleet-token", "oa-r2-index-access-key-id",
    "oa-r2-index-secret-access-key", "oa-r2-site-grant", "oa-r2-slack-bot-token", "oa-r2-slack-search-token",
    "oa-r2-source-access-key-id", "oa-r2-source-secret-access-key",
]

# What the stack registers with the daily scan off: accounts and their grants, the data and scratch buckets, the image
# repo, the secrets (the job's, the VM's, the fleet's), task logs and the site's dispatcher.
BASE = [
    ("oa-r2-cf-analytics-token", "gcp:secretmanager/secret:Secret"),
    ("oa-r2-cf-analytics-token-accessor", "gcp:secretmanager/secretIamMember:SecretIamMember"),
    ("oa-r2-cf-pages-token", "gcp:secretmanager/secret:Secret"),
    ("oa-r2-cf-pages-token-accessor", "gcp:secretmanager/secretIamMember:SecretIamMember"),
    ("oa-r2-d1-token", "gcp:secretmanager/secret:Secret"),
    ("oa-r2-d1-token-accessor", "gcp:secretmanager/secretIamMember:SecretIamMember"),
    ("oa-r2-fleet-token", "gcp:secretmanager/secret:Secret"),
    ("oa-r2-index-access-key-id", "gcp:secretmanager/secret:Secret"),
    ("oa-r2-index-access-key-id-accessor", "gcp:secretmanager/secretIamMember:SecretIamMember"),
    ("oa-r2-index-secret-access-key", "gcp:secretmanager/secret:Secret"),
    ("oa-r2-index-secret-access-key-accessor", "gcp:secretmanager/secretIamMember:SecretIamMember"),
    ("oa-r2-site-grant", "gcp:secretmanager/secret:Secret"),
    ("oa-r2-site-grant-accessor", "gcp:secretmanager/secretIamMember:SecretIamMember"),
    ("oa-r2-slack-bot-token", "gcp:secretmanager/secret:Secret"),
    ("oa-r2-slack-bot-token-accessor", "gcp:secretmanager/secretIamMember:SecretIamMember"),
    ("oa-r2-slack-search-token", "gcp:secretmanager/secret:Secret"),
    ("oa-r2-slack-search-token-accessor", "gcp:secretmanager/secretIamMember:SecretIamMember"),
    ("oa-r2-source-access-key-id", "gcp:secretmanager/secret:Secret"),
    ("oa-r2-source-access-key-id-accessor", "gcp:secretmanager/secretIamMember:SecretIamMember"),
    ("oa-r2-source-secret-access-key", "gcp:secretmanager/secret:Secret"),
    ("oa-r2-source-secret-access-key-accessor", "gcp:secretmanager/secretIamMember:SecretIamMember"),
    ("oa-r2-task-log-view", "disky:gcp:TaskLogView"),
    ("oa-r2-task-log-view-reader", "gcp:logging/logViewIamMember:LogViewIamMember"),
    ("oa-r2-task-log-view-view", "gcp:logging/logView:LogView"),
    ("oa-r2-task-logs", "disky:gcp:TaskLogBucket"),
    ("oa-r2-task-logs-bucket", "gcp:logging/projectBucketConfig:ProjectBucketConfig"),
    ("oa-r2-task-logs-sink", "gcp:logging/projectSink:ProjectSink"),
    ("r2-builder", "disky:gcp:JobAccount"),
    ("r2-builder", "gcp:serviceaccount/account:Account"),
    ("r2-builder-logging.logWriter", "gcp:projects/iAMMember:IAMMember"),
    ("r2-data", "gcp:storage/bucket:Bucket"),
    ("r2-data-builder", "gcp:storage/bucketIAMMember:BucketIAMMember"),
    ("r2-data-job", "gcp:storage/bucketIAMMember:BucketIAMMember"),
    ("r2-data-job-viewer", "gcp:storage/bucketIAMMember:BucketIAMMember"),
    ("r2-data-vm", "gcp:storage/bucketIAMMember:BucketIAMMember"),
    ("r2-data-vm-viewer", "gcp:storage/bucketIAMMember:BucketIAMMember"),
    ("r2-dispatch", "disky:gcp:JobAccount"),
    ("r2-dispatch", "gcp:serviceaccount/account:Account"),
    ("r2-fleet-secrets", "disky:gcp:Secrets"),
    ("r2-images", "gcp:artifactregistry/repository:Repository"),
    ("r2-images-builder", "gcp:artifactregistry/repositoryIamMember:RepositoryIamMember"),
    ("r2-images-job", "gcp:artifactregistry/repositoryIamMember:RepositoryIamMember"),
    ("r2-images-vm", "gcp:artifactregistry/repositoryIamMember:RepositoryIamMember"),
    ("r2-job", "disky:gcp:JobAccount"),
    ("r2-job", "gcp:serviceaccount/account:Account"),
    ("r2-job-actor-oa-r2-usage-job", "gcp:serviceaccount/iAMMember:IAMMember"),
    ("r2-job-batch.agentReporter", "gcp:projects/iAMMember:IAMMember"),
    ("r2-job-batch.jobsEditor", "gcp:projects/iAMMember:IAMMember"),
    ("r2-job-logging.logWriter", "gcp:projects/iAMMember:IAMMember"),
    ("r2-job-monitoring.viewer", "gcp:projects/iAMMember:IAMMember"),
    ("r2-labeled", "pulumi:providers:gcp"),
    ("r2-scratch", "gcp:storage/bucket:Bucket"),
    ("r2-scratch-builder", "gcp:storage/bucketIAMMember:BucketIAMMember"),
    ("r2-scratch-job", "gcp:storage/bucketIAMMember:BucketIAMMember"),
    ("r2-scratch-job-viewer", "gcp:storage/bucketIAMMember:BucketIAMMember"),
    ("r2-scratch-vm-viewer", "gcp:storage/bucketIAMMember:BucketIAMMember"),
    ("r2-secrets", "disky:gcp:Secrets"),
    ("r2-site", "disky:gcp:SiteDispatcher"),
    ("r2-site-act-oa-r2-usage-job", "gcp:serviceaccount/iAMMember:IAMMember"),
    ("r2-site-batch-jobsEditor", "gcp:projects/iAMMember:IAMMember"),
    ("r2-site-reapply-reader", "gcp:storage/bucketIAMMember:BucketIAMMember"),
    ("r2-vm", "disky:gcp:JobAccount"),
    ("r2-vm", "gcp:serviceaccount/account:Account"),
    ("r2-vm-logging.logWriter", "gcp:projects/iAMMember:IAMMember"),
    ("r2-vm-monitoring.viewer", "gcp:projects/iAMMember:IAMMember"),
    ("r2-vm-secret-oa-r2-cf-analytics-token", "gcp:secretmanager/secretIamMember:SecretIamMember"),
    ("r2-vm-secret-oa-r2-d1-token", "gcp:secretmanager/secretIamMember:SecretIamMember"),
    ("r2-vm-secret-oa-r2-index-access-key-id", "gcp:secretmanager/secretIamMember:SecretIamMember"),
    ("r2-vm-secret-oa-r2-index-secret-access-key", "gcp:secretmanager/secretIamMember:SecretIamMember"),
    ("r2-vm-secret-oa-r2-site-grant", "gcp:secretmanager/secretIamMember:SecretIamMember"),
    ("r2-vm-secret-oa-r2-slack-bot-token", "gcp:secretmanager/secretIamMember:SecretIamMember"),
    ("r2-vm-secret-oa-r2-source-access-key-id", "gcp:secretmanager/secretIamMember:SecretIamMember"),
    ("r2-vm-secret-oa-r2-source-secret-access-key", "gcp:secretmanager/secretIamMember:SecretIamMember"),
]

# The daily scan (`r2:dailyEnabled`): its Batch state changes' topic and recorder (`r2:scanEvents`, which a scheduled head
# needs: `BatchSubmitCron` refuses a cron whose job alerts no one on failure), the head's submitter and its scheduler job.
DAILY = [
    ("oa-r2-scan-events", "disky:gcp:BatchEvents"),
    ("oa-r2-scan-events", "gcp:cloudrunv2/service:Service"),
    ("oa-r2-scan-events", "gcp:pubsub/subscription:Subscription"),
    ("oa-r2-scan-events", "gcp:pubsub/topic:Topic"),
    ("oa-r2-scan-events-batch-publisher", "gcp:pubsub/topicIAMMember:TopicIAMMember"),
    ("oa-r2-scan-events-invoker", "gcp:cloudrunv2/serviceIamMember:ServiceIamMember"),
    ("oa-r2-scan-events-pubsub-agent", "gcp:projects/serviceIdentity:ServiceIdentity"),
    ("oa-r2-scan-events-pubsub-api", "gcp:projects/service:Service"),
    ("oa-r2-scan-events-pubsub-token", "gcp:serviceaccount/iAMMember:IAMMember"),
    ("oa-r2-scan-events-sa", "gcp:serviceaccount/account:Account"),
    ("oa-r2-usage-daily", "gcp:cloudscheduler/job:Job"),
    ("oa-r2-usage-submit", "gcp:cloudrunv2/job:Job"),
    ("oa-r2-usage-submit-dispatch-site", "gcp:cloudrunv2/jobIamMember:JobIamMember"),
    ("oa-r2-usage-submit-invoker", "gcp:cloudrunv2/jobIamMember:JobIamMember"),
    ("r2-daily", "disky:gcp:BatchSubmitCron"),
]


@pytest.mark.parametrize("daily_enabled", [False, True])
def test_independent_resources_and_optional_scheduler(daily_enabled: bool) -> None:
    config = {"r2:dailyEnabled": "true", "r2:scanEvents": "true"} if daily_enabled else {"r2:dailyEnabled": "false"}
    resources = run_program(config)
    assert sorted(resources) == sorted(BASE + (DAILY if daily_enabled else []))
    grants = sorted(
        (value["bucket"], value["role"], value["member"])
        for (_, typ), value in resources.items() if typ == "gcp:storage/bucketIAMMember:BucketIAMMember"
    )
    assert grants == sorted([
        ("oa-r2-usage-data", "roles/storage.objectCreator", f"serviceAccount:{sa('oa-r2-usage-builder')}"),
        ("oa-r2-usage-data", "roles/storage.objectAdmin", f"serviceAccount:{sa('oa-r2-usage-job')}"),
        ("oa-r2-usage-data", "roles/storage.bucketViewer", f"serviceAccount:{sa('oa-r2-usage-job')}"),
        ("oa-r2-usage-data", "roles/storage.objectAdmin", f"serviceAccount:{sa('oa-r2-usage-vm')}"),
        ("oa-r2-usage-data", "roles/storage.bucketViewer", f"serviceAccount:{sa('oa-r2-usage-vm')}"),
        ("oa-r2-usage-data", "roles/storage.objectViewer", f"serviceAccount:{sa('oa-r2-usage-dispatch')}"),
        ("oa-r2-usage-scratch", "roles/storage.objectViewer", f"serviceAccount:{sa('oa-r2-usage-builder')}"),
        ("oa-r2-usage-scratch", "roles/storage.objectAdmin", f"serviceAccount:{sa('oa-r2-usage-job')}"),
        ("oa-r2-usage-scratch", "roles/storage.bucketViewer", f"serviceAccount:{sa('oa-r2-usage-job')}"),
        ("oa-r2-usage-scratch", "roles/storage.bucketViewer", f"serviceAccount:{sa('oa-r2-usage-vm')}"),
    ])
    assert sorted(value["secretId"] for (_, typ), value in resources.items() if typ == "gcp:secretmanager/secret:Secret") == SECRETS
    if not daily_enabled:
        return
    assert scheduled(resources) == [("oa-r2-usage-daily", "oa-r2-usage-daily", "15 7 * * *", "Etc/UTC", run_uri("oa-r2-usage-submit"))]
    target = resources[("oa-r2-usage-daily", "gcp:cloudscheduler/job:Job")]["httpTarget"]
    assert (target["httpMethod"], target["oauthToken"]) == (
        "POST", {"serviceAccountEmail": sa("oa-r2-usage-job"), "scope": "https://www.googleapis.com/auth/cloud-platform"},
    )
    template, spec = submitter(resources, "oa-r2-usage-submit")
    assert (template["serviceAccount"], template["containers"][0]["image"]) == (sa("oa-r2-usage-job"), IMAGE)
    assert spec["allocationPolicy"]["serviceAccount"] == {"email": sa("oa-r2-usage-job")}
    assert spec["taskGroups"][0]["taskSpec"]["runnables"] == [{"container": {"imageUri": IMAGE, "volumes": ["/mnt/disks/r2-stage:/stage"]}}]
    assert spec["notifications"] == [{"message": {"type": "JOB_STATE_CHANGED"}, "pubsubTopic": EVENTS_TOPIC}]


def test_heads_get_one_scheduler_job_each() -> None:
    heads = [{"profile": "r2.yml", "schedule": "15 7 * * *"}, {"profile": "r2-meta.yml", "schedule": "15 8 * * *"}]
    resources = run_program({"r2:dailyEnabled": "true", "r2:scanEvents": "true", "r2:heads": dumps(heads)})
    assert scheduled(resources) == [
        ("oa-r2-usage-daily", "oa-r2-usage-daily", "15 7 * * *", "Etc/UTC", run_uri("oa-r2-usage-submit")),
        ("oa-r2-usage-daily-meta", "oa-r2-usage-daily-meta", "15 8 * * *", "Etc/UTC", run_uri("oa-r2-usage-submit-meta")),
    ]
    runnables = {name: submitter(resources, name)[1]["taskGroups"][0]["taskSpec"]["runnables"] for name in ("oa-r2-usage-submit", "oa-r2-usage-submit-meta")}
    assert runnables == {
        name: [{"container": {"imageUri": IMAGE, "volumes": [], "entrypoint": "dt-cloud", "commands": ["scan", "head", f"/app/job/profiles/{profile}"]}}]
        for name, profile in (("oa-r2-usage-submit", "r2.yml"), ("oa-r2-usage-submit-meta", "r2-meta.yml"))
    }
