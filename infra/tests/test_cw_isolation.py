"""CW isolation preparation: its buckets, image repository and secrets, and who reads or writes each."""

from pathlib import Path
import sys

import pulumi

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "gcp"))
from cw_isolation import prepare_credentials, prepare_isolation


class Mocks(pulumi.runtime.Mocks):
    def __init__(self) -> None:
        self.resources: dict[str, dict] = {}
        self.types: dict[str, str] = {}

    def new_resource(self, args: pulumi.runtime.MockResourceArgs):
        self.resources[args.name] = args.inputs
        self.types[args.name] = args.typ
        return f"{args.name}-id", args.inputs

    def call(self, args: pulumi.runtime.MockCallArgs):
        return {}


@pulumi.runtime.test
def test_additive_cw_foundation() -> pulumi.Output:
    mocks = Mocks()
    pulumi.runtime.set_mocks(mocks, project="fixture", stack="cw-s3", preview=False)
    member = "serviceAccount:cw-s3-job@fixture.iam.gserviceaccount.com"
    builder = "serviceAccount:cw-s3-builder@fixture.iam.gserviceaccount.com"
    resources = prepare_isolation("fixture", member, builder)

    def check(_: object) -> None:
        bucket_member = "gcp:storage/bucketIAMMember:BucketIAMMember"
        repo_member = "gcp:artifactregistry/repositoryIamMember:RepositoryIamMember"
        secret_member = "gcp:secretmanager/secretIamMember:SecretIamMember"
        assert mocks.types == {
            "cw-isolation-data": "gcp:storage/bucket:Bucket",
            "cw-isolation-data-job": bucket_member,
            "cw-isolation-data-job-viewer": bucket_member,
            "cw-isolation-scratch": "gcp:storage/bucket:Bucket",
            "cw-isolation-scratch-job": bucket_member,
            "cw-isolation-scratch-job-viewer": bucket_member,
            "cw-isolation-scratch-builder": bucket_member,
            "cw-isolation-images": "gcp:artifactregistry/repository:Repository",
            "cw-isolation-images-writer-0": repo_member,
            "cw-isolation-images-job": repo_member,
            "cw-isolation-cf-token": "gcp:secretmanager/secret:Secret",
            "cw-isolation-cf-token-job": secret_member,
            "cw-cf-analytics-token": "gcp:secretmanager/secret:Secret",
            "cw-cf-analytics-token-job": secret_member,
        }
        labels = {"app": "disky", "deployment": "cw"}
        data_rules = [
            {"action": {"type": "Delete"}, "condition": {"age": days, "matchesPrefixes": [prefix]}}
            for prefix, days in (("nf/work/", 14), ("nf/cache/", 14), ("nf/runs/", 30), ("meta-listing/", 30))
        ]
        for component, seconds, rules in (
            ("data", 604800, data_rules),
            ("scratch", 0, [{"action": {"type": "Delete"}, "condition": {"age": 7}}]),
        ):
            bucket = "oa-cw-s3-usage-" + component
            assert mocks.resources[f"cw-isolation-{component}"] == {
                "project": "fixture", "name": bucket, "location": "US-EAST1", "storageClass": "STANDARD",
                "uniformBucketLevelAccess": True, "publicAccessPrevention": "enforced", "forceDestroy": False,
                "labels": {**labels, "component": component}, "softDeletePolicy": {"retentionDurationSeconds": seconds},
                "lifecycleRules": rules,
            }
            assert mocks.resources[f"cw-isolation-{component}-job"] == {
                "bucket": bucket, "role": "roles/storage.objectAdmin", "member": member,
            }
            assert mocks.resources[f"cw-isolation-{component}-job-viewer"] == {
                "bucket": bucket, "role": "roles/storage.bucketViewer", "member": member,
            }
        assert mocks.resources["cw-isolation-scratch-builder"] == {
            "bucket": "oa-cw-s3-usage-scratch", "role": "roles/storage.objectViewer", "member": builder,
            "condition": {
                "title": "build-contexts",
                "description": "Only the build contexts under builds/",
                "expression": 'resource.name.startsWith("projects/_/buckets/oa-cw-s3-usage-scratch/objects/builds/")',
            },
        }
        repository = dict(mocks.resources["cw-isolation-images"])
        assert [policy["id"] for policy in repository.pop("cleanupPolicies")] == [
            "keep-deployment-tags", "keep-recent", "delete-old",
        ]
        assert repository == {
            "project": "fixture", "location": "us-central1", "repositoryId": "cw-s3-usage", "format": "DOCKER",
            "description": "cw deployment images (`scan`; `:latest` is the deployment's)",
            "labels": {"component": "images", "deployment": "cw"}, "cleanupPolicyDryRun": False,
        }
        for name, role, who in (
            ("cw-isolation-images-writer-0", "writer", builder),
            ("cw-isolation-images-job", "reader", member),
        ):
            assert mocks.resources[name] == {
                "project": "fixture", "location": "us-central1", "repository": "cw-s3-usage",
                "role": f"roles/artifactregistry.{role}", "member": who,
            }
        for name, secret_id in (
            ("cw-isolation-cf-token", "cw-s3-cf-pages-token"),
            ("cw-cf-analytics-token", "cw-s3-cf-analytics-token"),
        ):
            assert mocks.resources[name] == {
                "project": "fixture", "secretId": secret_id, "replication": {"auto": {}},
                "labels": {**labels, "component": "secret"},
            }
            assert mocks.resources[name + "-job"] == {
                "project": "fixture", "secretId": secret_id,
                "role": "roles/secretmanager.secretAccessor", "member": member,
            }

    return pulumi.Output.all(*[resource.id for resource in resources]).apply(check)


@pulumi.runtime.test
def test_separate_publisher_secret_containers() -> pulumi.Output:
    mocks = Mocks()
    pulumi.runtime.set_mocks(mocks, project="fixture", stack="cw-s3", preview=False)
    member = "serviceAccount:cw-s3-job@fixture.iam.gserviceaccount.com"
    resources = prepare_credentials("fixture", member)

    def check(_: object) -> None:
        expected = {}
        types = {}
        for suffix in ("access-key-id", "secret-access-key"):
            name = f"cw-isolation-r2-{suffix}"
            types[name] = "gcp:secretmanager/secret:Secret"
            types[name + "-job"] = "gcp:secretmanager/secretIamMember:SecretIamMember"
            expected[name] = {
                "project": "fixture", "secretId": f"cw-s3-isolated-r2-{suffix}",
                "replication": {"auto": {}},
                "labels": {"app": "disky", "deployment": "cw", "component": "secret"},
            }
            expected[name + "-job"] = {
                "project": "fixture", "secretId": f"cw-s3-isolated-r2-{suffix}",
                "role": "roles/secretmanager.secretAccessor", "member": member,
            }
        assert mocks.types == types
        assert mocks.resources == expected

    return pulumi.Output.all(*[resource.id for resource in resources]).apply(check)
