"""hf's deletion executor (`hf_sweep`) against a fake Hub: what it checks, what it would delete, what it does."""

import json
from dataclasses import dataclass, field

import pytest

from disky_cloud.hf_sweep import Reviewed, WriteError, refusal, run, target, whole_ref, Target

A, B, C, D, E = (c * 64 for c in "abcde")
GIT = "f" * 40


@dataclass
class FakeHub:
    """A namespace's buckets and repos; records every write."""
    namespace: str = "ns"
    buckets: dict = field(default_factory=dict)  # bucket → {path: xetHash}
    heads: dict = field(default_factory=dict)  # unit → default head
    refs_: dict = field(default_factory=dict)  # unit → {ref: commit}
    trees: dict = field(default_factory=dict)  # (unit, commit) → {path: version}
    lfs: dict = field(default_factory=dict)  # unit → stored oids
    fail: set = field(default_factory=set)  # write names that fail
    writes: list = field(default_factory=list)

    def _w(self, name, *args):
        if name in self.fail:
            raise WriteError(500, name, b"boom")
        self.writes.append((name, *args))

    def bucket_versions(self, bucket, paths):
        return {p: v for p, v in self.buckets[bucket].items() if p in paths}

    def bucket_delete(self, bucket, paths):
        self._w("bucket_delete", bucket, sorted(paths))
        return {}

    def head(self, unit):
        return self.heads.get(unit)

    def refs(self, unit):
        return self.refs_[unit]

    def tree_versions(self, unit, rev):
        return self.trees[unit, rev]

    def path_versions(self, unit, rev, paths):
        return {p: v for p, v in self.trees[unit, rev].items() if p in paths}

    def stored(self, unit):
        return self.lfs[unit]

    def commit_delete(self, unit, branch, parent, paths, summary):
        self._w("commit", unit, branch, parent, sorted(paths))
        return "c2"

    def purge(self, unit, oids):
        self._w("purge", unit, sorted(oids))

    def delete_branch(self, unit, branch):
        self._w("delete_branch", unit, branch)


def decisions(res):
    return sorted((d.path, d.decision, d.bytes, d.detail) for d in res.decisions)


def test_paths():
    assert [target("buckets/b/x/y.bin"), target("models/r/w.bin"), target("models/r/@history/step-1/w.bin/" + A)] == [
        Target("buckets/b", "x/y.bin"), Target("models/r", "w.bin"), Target("models/r", "w.bin/" + A, ref="step-1"),
    ]
    for bad in ("models/r/@history/@unlisted", "models/r", "other/x/y", "models/r/@history/step-1"):
        with pytest.raises(ValueError):
            target(bad)
    assert [whole_ref("models/r/@history/step-1/"), whole_ref("models/r/@history/step-1/w.bin/"), whole_ref("models/r/@history/@unlisted/")] == [
        ("models/r", "step-1"), None, None,
    ]
    assert [refusal(p) for p in ("models/", "models/r/", "models/r/@history/", "models/r/@history/@unlisted/", "models/r/@history/main/",
                                 "models/r/@history/main/w.bin", "models/r/@history/step-1/", "models/r/sub/", "buckets/b/")] == [
        "a whole kind", "a whole repo", "a repo's whole history", "@unlisted names no files", "the default branch",
        None, None, None, None,
    ]


def bucket_hub():
    return FakeHub(buckets={"b": {"same.bin": A, "changed.bin": E}})


def bucket_plan():
    return [Reviewed("buckets/b/same.bin", 10, A), Reviewed("buckets/b/changed.bin", 20, B), Reviewed("buckets/b/gone.bin", 30, C)]


def test_bucket_dry_run_writes_nothing():
    hub = bucket_hub()
    res = run(hub, bucket_plan())
    assert (decisions(res), hub.writes, res.freed) == (
        [("buckets/b/changed.bin", "skipped_overwritten", 0, "now " + E), ("buckets/b/gone.bin", "skipped_gone", 0, None),
         ("buckets/b/same.bin", "deleted", 10, None)],
        [], 10,
    )


def test_bucket_execute_deletes_only_the_unchanged():
    hub = bucket_hub()
    res = run(hub, bucket_plan(), execute=True)
    assert (hub.writes, res.freed, res.failed) == ([("bucket_delete", "b", ["same.bin"])], 10, False)


def test_bucket_failure_is_delete_failed():
    hub = bucket_hub()
    hub.fail.add("bucket_delete")
    res = run(hub, bucket_plan(), execute=True)
    assert ([d.decision for d in res.decisions if d.path == "buckets/b/same.bin"], res.failed) == (["delete_failed"], True)


def repo_hub():
    """`models/r`: main (h1) holds a.bin (A), b.bin (B), README (git) and keep.bin (E); `step-1` (s1) holds A and C;
    `step-2` (s2) holds D only. Stored: A–E."""
    return FakeHub(
        heads={"models/r": "h1"},
        refs_={"models/r": {"main": "h1", "step-1": "s1", "step-2": "s2"}},
        trees={
            ("models/r", "h1"): {"a.bin": A, "b.bin": B, "README.md": GIT, "keep.bin": E},
            ("models/r", "s1"): {"a.bin": A, "c.bin": C},
            ("models/r", "s2"): {"d.bin": D},
        },
        lfs={"models/r": {A, B, C, D, E}},
    )


def repo_plan():
    reviewed = [
        Reviewed("models/r/a.bin", 100, A),
        Reviewed("models/r/b.bin", 200, B),
        Reviewed("models/r/README.md", 1, GIT),
        Reviewed("models/r/@history/step-2/d.bin", 400, D),
        Reviewed("models/r/@history/step-1/c.bin", 300, C),
        Reviewed("models/r/@history/step-3/x.bin", 500, "9" * 64),
    ]
    return reviewed, ["models/r/a.bin", "models/r/@history/step-2/"]


def test_repo_dry_run_checks_references():
    hub = repo_hub()
    reviewed, prefixes = repo_plan()
    res = run(hub, reviewed, prefixes)
    assert (decisions(res), res.commits, res.branches, hub.writes, res.freed) == (
        [
            ("models/r/@history/step-1/c.bin", "kept_referenced", 0, "object held by step-1"),
            ("models/r/@history/step-2/d.bin", "deleted", 400, None),
            ("models/r/@history/step-3/x.bin", "skipped_gone", 0, None),
            ("models/r/README.md", "deleted", 0, "git file"),
            ("models/r/a.bin", "deleted", 0, "object held by step-1"),
            ("models/r/b.bin", "deleted", 200, None),
        ],
        [{"repo": "models/r", "parent": "h1", "files": 3}],
        [{"repo": "models/r", "branch": "step-2", "decision": "deleted"}],
        [], 600,
    )


def test_repo_execute_order_commit_purge_branch():
    hub = repo_hub()
    reviewed, prefixes = repo_plan()
    res = run(hub, reviewed, prefixes, execute=True)
    assert (hub.writes, res.commits, res.failed) == (
        [
            ("commit", "models/r", "main", "h1", ["README.md", "a.bin", "b.bin"]),
            ("purge", "models/r", [B, D]),
            ("delete_branch", "models/r", "step-2"),
        ],
        [{"repo": "models/r", "parent": "h1", "files": 3, "commit": "c2"}],
        False,
    )


def test_repo_changed_head_file_is_skipped():
    hub = repo_hub()
    hub.trees["models/r", "h1"]["b.bin"] = E
    reviewed, _ = repo_plan()
    res = run(hub, [r for r in reviewed if r.path == "models/r/b.bin"], execute=True)
    assert (decisions(res), hub.writes) == ([("models/r/b.bin", "skipped_overwritten", 0, "now " + E)], [])


def test_commit_failure_deletes_nothing_from_the_tree():
    hub = repo_hub()
    hub.fail.add("commit")
    reviewed, prefixes = repo_plan()
    res = run(hub, reviewed, prefixes, execute=True)
    assert ([w[0] for w in hub.writes], sorted(d.path for d in res.decisions if d.decision == "delete_failed"), res.failed) == (
        ["purge", "delete_branch"], ["models/r/README.md", "models/r/a.bin", "models/r/b.bin"], True,
    )


def test_a_branch_whose_head_holds_unstaged_objects_stays():
    hub = repo_hub()
    hub.trees["models/r", "s2"] = {"d.bin": D, "other.bin": "8" * 64}
    reviewed, prefixes = repo_plan()
    res = run(hub, reviewed, prefixes, execute=True)
    assert (res.branches, [w[0] for w in hub.writes]) == (
        [{"repo": "models/r", "branch": "step-2", "decision": "kept_referenced", "detail": "1 objects at its head aren't staged"}],
        ["commit", "purge"],
    )


def test_refused_items_stop_the_run():
    with pytest.raises(ValueError, match="a whole repo"):
        run(repo_hub(), [], ["models/r/"])


def test_default_branch_other_than_main_is_refused():
    hub = repo_hub()
    hub.refs_["models/r"] = {"dev": "h1"}
    res = run(hub, [Reviewed("models/r/b.bin", 200, B)], execute=True)
    assert (decisions(res), hub.writes) == ([("models/r/b.bin", "refused", 0, "default branch isn't 'main'")], [])


def test_unversioned_rows_are_refused():
    res = run(bucket_hub(), [Reviewed("buckets/b/same.bin", 10, None)])
    assert decisions(res) == [("buckets/b/same.bin", "refused", 0, "no reviewed version (re-stage after a fresh scan)")]


def whoami(role="fineGrained", names=("me",), glob=()):
    scoped = [{"entity": {"type": "user", "name": n}, "permissions": ["repo.write"]} for n in names]
    return {"name": "me", "auth": {"type": "access_token", "accessToken": {"role": role, "fineGrained": {"scoped": scoped, "global": list(glob)}}}}


def test_token_must_be_scoped_to_the_namespace_alone():
    from disky_cloud.hf_sweep import check_token, token_scope
    assert token_scope(whoami(glob=["discussion.write"])) == ("fineGrained", ["me"], ["discussion.write"])
    check_token(whoami(), "me")
    for who, msg in [
        (whoami(role="write"), "token role 'write': use a fine-grained token scoped to me only"),
        (whoami(names=("me", "open-athena")), "token scoped to ['me', 'open-athena'], not exactly ['me']"),
        (whoami(names=()), "token scoped to [], not exactly ['me']"),
    ]:
        with pytest.raises(ValueError) as e:
            check_token(who, "me")
        assert str(e.value) == msg


def write_plan(tmp_path, **plan) -> str:
    f = tmp_path / "plan.json"
    f.write_text(json.dumps({"name": "p", "plan_id": 7, **plan}))
    return str(f)


def test_the_plan_is_the_namespace_s_bucket(tmp_path):
    from disky_cloud.hf_sweep import load_plan, reviewed_scans
    plan = load_plan(write_plan(tmp_path, bucket="me", sweep=["models/r/@history/step-2/"], objects=["buckets/b/x.bin"],
                                as_of={"buckets/b/x.bin": "S1"}), "me")
    assert (plan.sweep, plan.objects, reviewed_scans(plan, "S2")) == (
        ["models/r/@history/step-2/"], ["buckets/b/x.bin"],
        {"S2": (["models/r/@history/step-2/"], []), "S1": ([], ["buckets/b/x.bin"])},
    )
    with pytest.raises(ValueError) as e:
        load_plan(write_plan(tmp_path, bucket="open-athena", sweep=["models/r/@history/step-2/"]), "me")
    assert str(e.value) == "plan bucket 'open-athena' isn't the namespace 'me'"


def test_review_reads_each_item_at_its_scan(tmp_path, monkeypatch):
    import pyarrow as pa
    import pyarrow.parquet as pq

    from disky_cloud import sweep_source
    from disky_cloud.hf_sweep import load_plan, review

    calls = []

    def fake(store, scan, bucket, prefixes, exact, out):
        calls.append((store, scan, bucket, prefixes, exact, str(out.relative_to(tmp_path))))
        out.parent.mkdir(parents=True, exist_ok=True)
        rows = {"S1": [("buckets/b/x.bin", 3, A)], "S2": [("models/r/@history/step-2/d.bin", 4, None)]}[scan]
        pq.write_table(pa.table({"path": [r[0] for r in rows], "size": [r[1] for r in rows], "version": [r[2] for r in rows]}), out)
        return str(out)

    monkeypatch.setattr(sweep_source, "review_source", fake)
    plan = load_plan(write_plan(tmp_path, bucket="me", sweep=["models/r/@history/step-2/"], objects=["buckets/b/x.bin"],
                                as_of={"buckets/b/x.bin": "S1"}), "me")
    assert (review(plan, "S2", "r2://store", str(tmp_path)), calls) == (
        [Reviewed("buckets/b/x.bin", 3, A), Reviewed("models/r/@history/step-2/d.bin", 4, None)],
        [("r2://store", "S1", "me", [], ["buckets/b/x.bin"], "review/S1.parquet"),
         ("r2://store", "S2", "me", ["models/r/@history/step-2/"], [], "review/S2.parquet")],
    )


def test_a_store_without_versions_reviews_none(tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq

    from disky_cloud.hf_sweep import load_reviewed
    f = tmp_path / "r.parquet"
    pq.write_table(pa.table({"path": ["buckets/b/x.bin"], "size": [3]}), f)
    assert load_reviewed(str(f)) == [Reviewed("buckets/b/x.bin", 3, None)]


def band(prefix, objects=0, bytes=0, gone=0, overwritten=0):
    return {"prefix": prefix, "bytes": bytes, "objects": objects, "gone": gone, "overwritten": overwritten, "drift_new": 0}


def repo_plan_doc():
    from disky_cloud.sweep import Plan
    reviewed, _ = repo_plan()
    return reviewed, Plan(name="p", bucket="ns", plan_id=7, sweep=["models/r/@history/step-2/"], objects=[
        "models/r/a.bin", "models/r/b.bin", "models/r/README.md", "models/r/@history/step-1/c.bin", "models/r/@history/step-3/x.bin",
    ])


def test_summary_bands_leave_unfinished_items_staged():
    from disky_cloud.hf_sweep import summary
    reviewed, plan = repo_plan_doc()
    res = run(repo_hub(), reviewed, plan.sweep, execute=True)
    assert summary(res, plan, 1700000000) == {
        "mode": "real", "bucket": "ns", "deleted_objects": 4, "deleted_bytes": 600, "skipped_gone": 1,
        "skipped_overwritten": 0, "drift_new": 0, "delete_failed": 0, "kept_referenced": 1, "refused": 0,
        "min_soft_delete_days": 0, "soft_delete_days": 0, "finished_ts": 1700000000,
        "bands": [  # step-1/c.bin's object is held by step-1: no band, so it stays staged
            band("models/r/@history/step-2/", objects=1, bytes=400), band("models/r/a.bin", objects=1),
            band("models/r/b.bin", objects=1, bytes=200), band("models/r/README.md", objects=1),
            band("models/r/@history/step-3/x.bin", gone=1),
        ],
    }


def test_a_kept_branch_keeps_its_item_staged():
    from disky_cloud.hf_sweep import bands
    reviewed, plan = repo_plan_doc()
    hub = repo_hub()
    hub.trees["models/r", "s2"] = {"d.bin": D, "other.bin": "8" * 64}
    assert [b["prefix"] for b in bands(run(hub, reviewed, plan.sweep), plan)] == [
        "models/r/a.bin", "models/r/b.bin", "models/r/README.md", "models/r/@history/step-3/x.bin",
    ]
