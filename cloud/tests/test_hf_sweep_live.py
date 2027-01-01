"""hf's deletion executor against the real Hub, in a namespace of our own (specs/hf-deletion.md "Test namespace").

Skipped unless `HF_TEST_TOKEN` (a fine-grained token scoped to that namespace alone: `dt-cloud hf-sweep check-token`)
and `HF_TEST_NAMESPACE` are set. Run by hand, never in CI:

    HF_TEST_NAMESPACE=<user> pytest cloud/tests/test_hf_sweep_live.py

It creates a private model repo and a private Storage Bucket named `disky-sweep-test-<time>`, runs `dt-cloud hf-sweep
run` on a site-shaped `plan.json` dry and then for real, checks its summaries and what's left, and deletes both (only
what it created).
"""

import json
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

    from disky_cloud.hf_sweep import check_token
    from disky.find.bulk_hf import HfClient

    check_token(HfClient(token=TOKEN).get_json("/api/whoami-v2"), NS)
    api = HfApi(token=TOKEN)
    name = f"disky-sweep-test-{time.strftime('%Y%m%d-%H%M%S')}"
    repo, bucket = f"{NS}/{name}", f"{NS}/{name}"
    made = []
    try:
        api.create_repo(repo, private=True)
        made.append(lambda: api.delete_repo(repo))
        api.create_bucket(bucket, private=True)
        made.append(lambda: api.delete_bucket(bucket))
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
        for undo in reversed(made):
            undo()


def cli_run(run_dir, reviewed, *args) -> dict:
    """`dt-cloud hf-sweep run` on RUN_DIR (its `plan.json`, the review from `reviewed`): its summary file."""
    from click.testing import CliRunner

    from disky_cloud.hf_sweep_cli import cli

    res = CliRunner().invoke(cli, ["run", "-n", NS, "-d", "S", "-r", str(reviewed), "-T", "HF_TEST_TOKEN", *args, str(run_dir)])
    assert res.exit_code == 0, res.output
    name = "deleted" if "-x" in args else "would-delete"
    return {**json.loads((run_dir / f"{name}-summary.json").read_text()), "finished_ts": 0}


def test_live_dry_run_then_execute(fixtures, tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq

    from disky.find.bulk_hf import HfClient

    from disky_cloud.hf_sweep import Hub

    name = fixtures
    client = HfClient(token=TOKEN)
    hub = Hub(NS, client, TOKEN)
    unit = f"models/{name}"
    main = hub.tree_versions(unit, hub.head(unit))
    step2 = hub.tree_versions(unit, hub.refs(unit)["step-2"])
    bucket = hub.bucket_versions(name, ["x.bin", "y.bin"])
    rows = [  # the review source's rows, as `review_source` writes them
        (f"{unit}/a.bin", 4096, main["a.bin"]),
        (f"{unit}/README.md", 10, main["README.md"]),
        (f"{unit}/@history/step-2/d.bin", 4096, step2["d.bin"]),
        (f"buckets/{name}/x.bin", 4096, bucket["x.bin"]),
    ]
    reviewed = tmp_path / "reviewed.parquet"
    pq.write_table(pa.table({"path": [r[0] for r in rows], "size": [r[1] for r in rows], "version": [r[2] for r in rows]}), reviewed)
    plan = {"name": "live", "plan_id": 1, "bucket": NS, "sweep": [f"{unit}/@history/step-2/"],
            "objects": [f"{unit}/a.bin", f"{unit}/README.md", f"buckets/{name}/x.bin"], "as_of": {}}
    runs = {}
    for mode in ("dry", "real"):
        runs[mode] = tmp_path / mode
        runs[mode].mkdir()
        (runs[mode] / "plan.json").write_text(json.dumps(plan))

    band = lambda prefix, objects, bytes: {"prefix": prefix, "bytes": bytes, "objects": objects, "gone": 0, "overwritten": 0, "drift_new": 0}
    # a.bin's object is held by step-1 (branched from main after it was added): it leaves main's tree, freeing nothing
    expected = {
        "bucket": NS, "deleted_objects": 4, "deleted_bytes": 8192, "skipped_gone": 0, "skipped_overwritten": 0,
        "drift_new": 0, "delete_failed": 0, "kept_referenced": 0, "refused": 0, "min_soft_delete_days": 0,
        "soft_delete_days": 0, "finished_ts": 0,
        "bands": [band(f"{unit}/@history/step-2/", 1, 4096), band(f"buckets/{name}/x.bin", 1, 4096),
                  band(f"{unit}/README.md", 1, 0), band(f"{unit}/a.bin", 1, 0)],
    }
    assert cli_run(runs["dry"], reviewed) == {"mode": "dry", **expected}
    fresh = Hub(NS, client, TOKEN)
    assert fresh.tree_versions(unit, fresh.head(unit)) == main  # a dry run wrote nothing

    assert cli_run(runs["real"], reviewed, "-x") == {"mode": "real", **expected}
    after = Hub(NS, client, TOKEN)
    new_main = after.tree_versions(unit, after.head(unit))
    stored = after.stored(unit)
    assert (
        sorted(new_main), set(after.refs(unit)) - {"main"}, main["a.bin"] in stored, step2["d.bin"] in stored,
        sorted(after.bucket_versions(name, ["x.bin", "y.bin"])),
    ) == ([".gitattributes", "b.bin", "keep.bin"], {"step-1"}, True, False, ["y.bin"])  # `.gitattributes`: every new repo has it
