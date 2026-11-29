"""hf's deletion executor against the real Hub, in a namespace of our own (specs/hf-deletion.md "Test namespace").

Skipped unless `HF_TEST_TOKEN` (a fine-grained token scoped to that namespace alone: `dt-cloud hf-sweep check-token`)
and `HF_TEST_NAMESPACE` are set. Run by hand, never in CI:

    HF_TEST_NAMESPACE=<user> pytest cloud/tests/test_hf_sweep_live.py

It creates a private model repo and a private Storage Bucket named `disky-sweep-test-<time>`, runs the executor
dry and then for real, checks what's left, and deletes both (only what it created).
"""

import os
import time

import pytest

TOKEN = os.environ.get("HF_TEST_TOKEN")
NS = os.environ.get("HF_TEST_NAMESPACE")
pytestmark = pytest.mark.skipif(not (TOKEN and NS), reason="HF_TEST_TOKEN and HF_TEST_NAMESPACE unset")


def blob(tag: str, n: int = 4096) -> bytes:
    """Distinct content per tag (so each is its own LFS object)."""
    return (tag.encode() * (n // len(tag) + 1))[:n]


@pytest.fixture(scope="module")
def fixtures():
    from huggingface_hub import HfApi

    from dt_cloud.hf_sweep import check_token
    from disk_tree.find.bulk_hf import HfClient

    check_token(HfClient(token=TOKEN).get_json("/api/whoami-v2"), NS)
    api = HfApi(token=TOKEN)
    name = f"disky-sweep-test-{time.strftime('%Y%m%d-%H%M%S')}"
    repo, bucket = f"{NS}/{name}", f"{NS}/{name}"
    api.create_repo(repo, private=True)
    api.create_bucket(bucket, private=True)
    try:
        up = lambda data, path, rev="main": api.upload_file(path_or_fileobj=data, path_in_repo=path, repo_id=repo, revision=rev)
        up(blob("A"), "a.bin")
        up(blob("B"), "b.bin")
        up(b"# fixture\n", "README.md")
        up(blob("K1"), "keep.bin")
        api.create_branch(repo, branch="step-1")
        up(blob("C"), "c.bin", "step-1")
        api.create_branch(repo, branch="step-2", revision="main")
        up(blob("D"), "d.bin", "step-2")
        up(blob("K2"), "keep.bin")  # keep.bin's first version (K1) is now history on main
        api.batch_bucket_files(bucket, add=[(blob("X"), "x.bin"), (blob("Y"), "y.bin")])
        yield name
    finally:
        api.delete_repo(repo)
        api.delete_bucket(bucket)


def test_live_dry_run_then_execute(fixtures):
    from disk_tree.find.bulk_hf import HfClient

    from dt_cloud.hf_sweep import Hub, Reviewed, run

    name = fixtures
    client = HfClient(token=TOKEN)
    hub = Hub(NS, client, TOKEN)
    unit = f"models/{name}"
    head = hub.head(unit)
    refs = hub.refs(unit)
    main = hub.tree_versions(unit, head)
    step2 = hub.tree_versions(unit, refs["step-2"])
    bucket = hub.bucket_versions(name, ["x.bin", "y.bin"])
    reviewed = [
        Reviewed(f"{unit}/a.bin", 4096, main["a.bin"]),
        Reviewed(f"{unit}/README.md", 10, main["README.md"]),
        Reviewed(f"{unit}/@history/step-2/d.bin", 4096, step2["d.bin"]),
        Reviewed(f"buckets/{name}/x.bin", 4096, bucket["x.bin"]),
    ]
    prefixes = [f"{unit}/@history/step-2/"]

    dry = run(hub, reviewed, prefixes)
    assert (sorted((d.path.split("/", 2)[2], d.decision) for d in dry.decisions), dry.branches) == (
        [("@history/step-2/d.bin", "deleted"), ("README.md", "deleted"), ("a.bin", "deleted"), ("x.bin", "deleted")],
        [{"repo": unit, "branch": "step-2", "decision": "deleted"}],
    )
    fresh = Hub(NS, client, TOKEN)
    assert fresh.tree_versions(unit, fresh.head(unit)) == main  # a dry run wrote nothing

    hub = Hub(NS, client, TOKEN)  # fresh tree cache
    res = run(hub, reviewed, prefixes, execute=True)
    assert not res.failed, res.as_json()
    after = Hub(NS, client, TOKEN)
    new_main = after.tree_versions(unit, after.head(unit))
    stored = after.stored(unit)
    # a.bin's object is held by step-1 (branched from main after it was added); d.bin's only by step-2
    assert (
        sorted(new_main), set(after.refs(unit)) - {"main"}, main["a.bin"] in stored, step2["d.bin"] in stored,
        sorted(after.bucket_versions(name, ["x.bin", "y.bin"])),
    ) == (["b.bin", "keep.bin"], {"step-1"}, True, False, ["y.bin"])
