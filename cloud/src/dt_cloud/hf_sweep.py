"""hf's deletion executor (specs/hf-deletion.md phase 2): a reviewed plan's Hub paths, deleted on the Hub.

A plan names paths in a namespace's listing (``find/bulk_hf.py``'s layout, relative to the namespace):

    buckets/<b>/<path>                              a Storage Bucket file: the bucket's ``batch`` ``deleteFile``
    <kind>/<repo>/<path>                            a file of the default branch's tree: a commit deleting it (on the
                                                    reviewed head), then its LFS object purged unless a kept ref holds it
    <kind>/<repo>/@history/<ref>/<filename>[/<oid>] an old LFS version: its object purged unless a kept ref holds it
    <kind>/<repo>/@history/<ref>/  (an item)        the ref's versions purged, then the branch deleted (never the default)

Every object is checked against the content id it was reviewed at (the listing's ``version``): a bucket file's
``xetHash``, a tree file's LFS oid (else ``xetHash``, else git blob oid), an old version's LFS oid. A purge reads the
tree at the head of every ref the run keeps (every ref but the branches it deletes, the default branch as it is after
the run's commit) and keeps any object found there (``kept_referenced``). Nothing here can be undone: the Hub has no
restore.

A dry run (the default) makes every check and the reference check, writes the decision log and the bytes it expects
to free, and writes nothing to the Hub. ``execute=True`` deletes. A failed write is ``delete_failed`` and nothing is
retried with a fresh hash.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional
from urllib.parse import quote, urlencode

from disk_tree.find.bulk_hf import DEFAULT_ENDPOINT, HISTORY_DIR, REPO_KINDS, UNLISTED, HfClient, Response

DEFAULT_BRANCH = "main"
BATCH = 1000  # bucket batch lines, LFS purge oids, paths-info paths: per request

# --- decisions ------------------------------------------------------------------

DELETED = "deleted"
OVERWRITTEN = "skipped_overwritten"
GONE = "skipped_gone"
KEPT = "kept_referenced"
FAILED = "delete_failed"
REFUSED = "refused"


@dataclass(frozen=True)
class Reviewed:
    """One reviewed object: its namespace-relative path, size and content id (``version``) at review."""
    path: str
    size: int
    version: Optional[str]


@dataclass
class Decision:
    path: str
    decision: str
    bytes: int = 0  # the bytes this frees (0 for a deleted tree file whose object a kept ref holds)
    detail: Optional[str] = None


@dataclass
class Result:
    namespace: str
    execute: bool
    decisions: list[Decision] = field(default_factory=list)
    branches: list[dict] = field(default_factory=list)  # {repo, branch, decision, detail}
    commits: list[dict] = field(default_factory=list)  # {repo, parent, commit | error, files}

    def totals(self) -> dict:
        out: dict = defaultdict(lambda: {"objects": 0, "bytes": 0})
        for d in self.decisions:
            out[d.decision]["objects"] += 1
            out[d.decision]["bytes"] += d.bytes
        return dict(out)

    @property
    def freed(self) -> int:
        return sum(d.bytes for d in self.decisions if d.decision == DELETED)

    @property
    def failed(self) -> bool:
        return any(d.decision == FAILED for d in self.decisions) or any(b["decision"] == FAILED for b in self.branches)

    def as_json(self) -> dict:
        return {
            "namespace": self.namespace, "execute": self.execute, "freed": self.freed, "totals": self.totals(),
            "commits": self.commits, "branches": self.branches,
            "decisions": [{k: v for k, v in vars(d).items() if v is not None} for d in self.decisions],
        }


# --- what a path is ---------------------------------------------------------------

@dataclass(frozen=True)
class Target:
    """A reviewed path's place: ``unit`` (``buckets/<b>`` or ``<kind>/<repo>``), ``rel`` within it, and for an old
    version its ``ref``."""
    unit: str
    rel: str
    ref: Optional[str] = None

    @property
    def bucket(self) -> bool:
        return self.unit.startswith("buckets/")


def target(path: str) -> Target:
    """Where a namespace-relative path lives; ``ValueError`` for what no Hub operation deletes (``@unlisted``,
    a path outside the four kinds)."""
    parts = path.split("/")
    if len(parts) < 3 or parts[0] not in ("buckets", *REPO_KINDS) or not all(parts):
        raise ValueError(f"not a deletable hf path: {path!r}")
    unit, rest = "/".join(parts[:2]), parts[2:]
    if parts[0] != "buckets" and rest[0] == HISTORY_DIR:
        if len(rest) < 3 or rest[1] == UNLISTED:
            raise ValueError(f"not a deletable hf path: {path!r}")
        return Target(unit, "/".join(rest[2:]), ref=rest[1])
    return Target(unit, "/".join(rest))


def whole_ref(prefix: str) -> Optional[tuple[str, str]]:
    """A plan prefix naming one ref's whole history, ``<kind>/<repo>/@history/<ref>/`` → (unit, ref); else None."""
    parts = prefix.rstrip("/").split("/")
    if len(parts) == 4 and parts[0] in REPO_KINDS and parts[2] == HISTORY_DIR and parts[3] != UNLISTED:
        return "/".join(parts[:2]), parts[3]
    return None


def refusal(prefix: str) -> Optional[str]:
    """Why a staged prefix can't be executed (a whole kind, repo or history, ``@unlisted``, the default branch); None
    when it can. The site's `STAGE_REFUSE` refuses the same at staging; this is the executor's own guard."""
    parts = prefix.rstrip("/").split("/")
    if len(parts) == 1:
        return "a whole kind"
    if parts[0] in REPO_KINDS:
        if len(parts) == 2:
            return "a whole repo"
        if parts[2] == HISTORY_DIR:
            if len(parts) == 3:
                return "a repo's whole history"
            if parts[3] == UNLISTED:
                return "@unlisted names no files"
            if len(parts) == 4 and parts[3] == DEFAULT_BRANCH:
                return "the default branch"
    return None


# --- the Hub ----------------------------------------------------------------------

Writer = Callable[[str, str, dict, Optional[bytes]], Response]


def urllib_writer(method: str, url: str, headers: dict, body: Optional[bytes]) -> Response:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            return Response(r.status, {k.lower(): v for k, v in r.headers.items()}, r.read())
    except urllib.error.HTTPError as e:
        return Response(e.code, {k.lower(): v for k, v in e.headers.items()}, e.read())


class WriteError(RuntimeError):
    def __init__(self, status: int, what: str, body: bytes):
        self.status = status
        super().__init__(f"HTTP {status} for {what}: {body[:300].decode(errors='replace')}")


@dataclass
class Hub:
    """The executor's Hub calls: reads through :class:`HfClient` (rate-limited, paginated), the POST reads and the
    writes through ``writer`` (no retries: a failed write is the caller's ``delete_failed``)."""
    namespace: str
    client: HfClient
    token: str
    writer: Writer = urllib_writer
    endpoint: str = DEFAULT_ENDPOINT
    _trees: dict = field(default_factory=dict, repr=False)

    def _send(self, method: str, path: str, body: Optional[bytes] = None, ctype: Optional[str] = None) -> Response:
        headers = {"Authorization": f"Bearer {self.token}", **({"Content-Type": ctype} if ctype else {})}
        r = self.writer(method, f"{self.endpoint}{path}", headers, body)
        if r.status not in (200, 201, 204):
            raise WriteError(r.status, f"{method} {path}", r.body)
        return r

    def _repo(self, unit: str) -> str:
        kind, name = unit.split("/")
        return f"/api/{kind}/{self.namespace}/{quote(name)}"

    # buckets
    def bucket_versions(self, bucket: str, paths: list[str]) -> dict[str, str]:
        """Each existing path's current ``xetHash`` (a missing path is absent)."""
        out = {}
        for i in range(0, len(paths), BATCH):
            body = json.dumps({"paths": paths[i:i + BATCH]}).encode()
            r = self._send("POST", f"/api/buckets/{self.namespace}/{quote(bucket)}/paths-info", body, "application/json")
            for e in json.loads(r.body):
                if e.get("type", "file") == "file":
                    out[e["path"]] = e.get("xetHash")
        return out

    def bucket_delete(self, bucket: str, paths: list[str]) -> dict[str, str]:
        """Delete ``paths`` (≤ :data:`BATCH`); the ones the Hub reports failed, with why."""
        body = b"".join(json.dumps({"type": "deleteFile", "path": p}).encode() + b"\n" for p in paths)
        headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/x-ndjson"}
        r = self.writer("POST", f"{self.endpoint}/api/buckets/{self.namespace}/{quote(bucket)}/batch", headers, body)
        if r.status in (200, 422):
            failed = json.loads(r.body or b"{}").get("failed", []) if r.body else []
            out = {f.get("path", "?"): str(f.get("error") or f) for f in failed}
            if r.status == 422 and not out:
                out = {p: "HTTP 422" for p in paths}
            return out
        if r.status in (201, 204):
            return {}
        raise WriteError(r.status, f"bucket batch {bucket}", r.body)

    # repos
    def head(self, unit: str) -> Optional[str]:
        """The default branch's head commit (None: an empty repo)."""
        return self.client.get_json(self._repo(unit), [("expand[]", "sha")]).get("sha")

    def refs(self, unit: str) -> dict[str, str]:
        """Every ref (branches by name, tags / PRs / converts by full ref) → its target commit."""
        j = self.client.get_json(f"{self._repo(unit)}/refs", [("include_prs", "1")])
        out = {}
        for group in ("branches", "tags", "converts", "pullRequests"):
            for r in j.get(group) or []:
                out[r["name"] if group == "branches" else r["ref"]] = r["targetCommit"]
        return out

    def tree_versions(self, unit: str, rev: str) -> dict[str, str]:
        """Every file at ``rev`` → its content id (LFS oid, else ``xetHash``, else git blob oid). Cached per commit."""
        if (unit, rev) in self._trees:
            return self._trees[unit, rev]
        out = {}
        for e in self.client.paginate(f"{self._repo(unit)}/tree/{quote(rev, safe='')}", [("recursive", "true")]):
            if e.get("type") == "file":
                out[e["path"]] = version_of(e)
        self._trees[unit, rev] = out
        return out

    def path_versions(self, unit: str, rev: str, paths: list[str]) -> dict[str, str]:
        """Each existing path at ``rev`` → its content id."""
        out = {}
        for i in range(0, len(paths), BATCH):
            body = urlencode([("paths", p) for p in paths[i:i + BATCH]] + [("expand", "false")]).encode()
            r = self._send("POST", f"{self._repo(unit)}/paths-info/{quote(rev, safe='')}", body, "application/x-www-form-urlencoded")
            for e in json.loads(r.body):
                if e.get("type") == "file":
                    out[e["path"]] = version_of(e)
        return out

    def stored(self, unit: str) -> set[str]:
        """The LFS objects the repo stores (``lfs-files``: needs write access)."""
        from disk_tree.find.bulk_hf import _lfs_sha256
        return {_lfs_sha256(o) for o in self.client.paginate(f"{self._repo(unit)}/lfs-files", token=self.token)}

    def commit_delete(self, unit: str, branch: str, parent: str, paths: list[str], summary: str) -> str:
        lines = [{"key": "header", "value": {"summary": summary, "description": "", "parentCommit": parent}}]
        lines += [{"key": "deletedFile", "value": {"path": p}} for p in paths]
        body = b"".join(json.dumps(x).encode() + b"\n" for x in lines)
        r = self._send("POST", f"{self._repo(unit)}/commit/{quote(branch, safe='')}", body, "application/x-ndjson")
        return json.loads(r.body).get("commitOid", "")

    def purge(self, unit: str, oids: list[str]) -> None:
        for i in range(0, len(oids), BATCH):
            body = json.dumps({"deletions": {"sha": oids[i:i + BATCH], "rewriteHistory": True}}).encode()
            self._send("POST", f"{self._repo(unit)}/lfs-files/batch", body, "application/json")

    def delete_branch(self, unit: str, branch: str) -> None:
        self._send("DELETE", f"{self._repo(unit)}/branch/{quote(branch, safe='')}")


def version_of(entry: dict) -> Optional[str]:
    """A tree / paths-info entry's content id, as the listing records it."""
    return (entry.get("lfs") or {}).get("oid") or entry.get("xetHash") or entry.get("oid")


# --- the run ----------------------------------------------------------------------

def run(
    hub: Hub,
    reviewed: Iterable[Reviewed],
    prefixes: Iterable[str] = (),
    *,
    execute: bool = False,
    summary: str = "Delete reviewed files (disky staged plan)",
) -> Result:
    """Check every reviewed object, then (``execute``) delete: bucket files, then each repo's commit, then purges,
    then branch deletes."""
    res = Result(hub.namespace, execute)
    prefixes = list(prefixes)
    refused = {p: why for p in prefixes if (why := refusal(p))}
    if refused:
        raise ValueError(f"plan items no Hub operation deletes: {refused}")
    doomed: dict[str, set[str]] = defaultdict(set)  # repo → the branches whose whole history is staged
    for p in prefixes:
        if (w := whole_ref(p)):
            doomed[w[0]].add(w[1])

    buckets: dict[str, list[tuple[Reviewed, Target]]] = defaultdict(list)
    repos: dict[str, list[tuple[Reviewed, Target]]] = defaultdict(list)
    for r in reviewed:
        try:
            t = target(r.path)
        except ValueError as e:
            res.decisions.append(Decision(r.path, REFUSED, detail=str(e)))
            continue
        if r.version is None:
            res.decisions.append(Decision(r.path, REFUSED, detail="no reviewed version (re-stage after a fresh scan)"))
            continue
        (buckets if t.bucket else repos)[t.unit].append((r, t))

    for unit, items in sorted(buckets.items()):
        _bucket(hub, res, unit.split("/", 1)[1], items, execute)
    plans = [_repo_plan(hub, res, unit, items, doomed.get(unit, set())) for unit, items in sorted(repos.items())]
    plans += [_repo_plan(hub, res, unit, [], refs) for unit, refs in sorted(doomed.items()) if unit not in repos]
    for p in plans:
        if p:
            _commit(hub, res, p, execute, summary)
    for p in plans:
        if p:
            _purge(hub, res, p, execute)
    for p in plans:
        if p:
            _branches(hub, res, p, execute)
    return res


def _bucket(hub: Hub, res: Result, bucket: str, items: list[tuple[Reviewed, Target]], execute: bool) -> None:
    now = hub.bucket_versions(bucket, [t.rel for _, t in items])
    ok = []
    for r, t in items:
        cur = now.get(t.rel)
        if t.rel not in now:
            res.decisions.append(Decision(r.path, GONE))
        elif cur != r.version:
            res.decisions.append(Decision(r.path, OVERWRITTEN, detail=f"now {cur}"))
        else:
            ok.append((r, t))
    for i in range(0, len(ok), BATCH):
        chunk = ok[i:i + BATCH]
        failed: dict[str, str] = {}
        if execute:
            try:
                failed = hub.bucket_delete(bucket, [t.rel for _, t in chunk])
            except WriteError as e:
                failed = {t.rel: str(e) for _, t in chunk}
        for r, t in chunk:
            why = failed.get(t.rel)
            res.decisions.append(Decision(r.path, FAILED, detail=why) if why else Decision(r.path, DELETED, r.size))


@dataclass
class _RepoPlan:
    unit: str
    head: str
    refs: dict[str, str]
    doomed: set[str]
    tree: list[tuple[Reviewed, Target]]  # current-tree files to delete (checked)
    history: list[tuple[Reviewed, Target]]  # old versions to purge (checked)
    committed: bool = False  # the tree deletion landed (or, dry, would)
    purged: set[str] = field(default_factory=set)  # the objects purged (or, dry, that would be)


def _repo_plan(hub: Hub, res: Result, unit: str, items: list[tuple[Reviewed, Target]], doomed: set[str]) -> Optional[_RepoPlan]:
    head = hub.head(unit)
    if not head:
        res.decisions += [Decision(r.path, GONE, detail="empty repo") for r, _ in items]
        return None
    refs = hub.refs(unit)
    if refs.get(DEFAULT_BRANCH) != head:
        res.decisions += [Decision(r.path, REFUSED, detail=f"default branch isn't {DEFAULT_BRANCH!r}") for r, _ in items]
        return None
    tree = [(r, t) for r, t in items if t.ref is None]
    history = [(r, t) for r, t in items if t.ref is not None]
    now = hub.path_versions(unit, head, [t.rel for _, t in tree]) if tree else {}
    checked = []
    for r, t in tree:
        if t.rel not in now:
            res.decisions.append(Decision(r.path, GONE))
        elif now[t.rel] != r.version:
            res.decisions.append(Decision(r.path, OVERWRITTEN, detail=f"now {now[t.rel]}"))
        else:
            checked.append((r, t))
    stored = hub.stored(unit) if history or doomed else set()
    kept_history = []
    for r, t in history:
        if r.version not in stored:
            res.decisions.append(Decision(r.path, GONE))
        else:
            kept_history.append((r, t))
    return _RepoPlan(unit, head, refs, doomed & set(refs), checked, kept_history)


def _commit(hub: Hub, res: Result, p: _RepoPlan, execute: bool, summary: str) -> None:
    if not p.tree:
        return
    paths = [t.rel for _, t in p.tree]
    rec = {"repo": p.unit, "parent": p.head, "files": len(paths)}
    if execute:
        try:
            rec["commit"] = hub.commit_delete(p.unit, DEFAULT_BRANCH, p.head, paths, summary)
        except WriteError as e:
            rec["error"] = str(e)
            res.commits.append(rec)
            res.decisions += [Decision(r.path, FAILED, detail=str(e)) for r, _ in p.tree]
            p.tree = []
            return
    p.committed = True
    res.commits.append(rec)


def _purge(hub: Hub, res: Result, p: _RepoPlan, execute: bool) -> None:
    """The run's objects (deleted tree files' LFS oids, old versions) purged unless a kept ref's head holds them."""
    deleted = {t.rel for _, t in p.tree}
    holders: dict[str, str] = {}  # oid → the kept ref holding it
    for ref, commit in sorted(p.refs.items()):
        if ref in p.doomed:
            continue
        files = hub.tree_versions(p.unit, commit)
        if ref == DEFAULT_BRANCH:
            files = {k: v for k, v in files.items() if k not in deleted}
        for v in files.values():
            holders.setdefault(v, ref)
    candidates = [(r, t) for r, t in p.tree + p.history if _purgeable(r.version)]
    plain = [(r, t) for r, t in p.tree if not _purgeable(r.version)]
    # a plain git file is gone with the commit; its bytes were never billed
    res.decisions += [Decision(r.path, DELETED, 0, detail="git file") for r, _ in plain]
    purge: dict[str, list[Reviewed]] = defaultdict(list)
    for r, t in candidates:
        if r.version in holders:
            res.decisions.append(Decision(r.path, DELETED if t.ref is None else KEPT, 0, detail=f"object held by {holders[r.version]}"))
        else:
            purge[r.version].append(r)
    oids = sorted(purge)
    err = None
    if execute and oids:
        try:
            hub.purge(p.unit, oids)
        except WriteError as e:
            err = str(e)
    for oid in oids:
        for i, r in enumerate(purge[oid]):
            # an object several paths point at frees its bytes once
            res.decisions.append(Decision(r.path, FAILED, detail=err) if err else Decision(r.path, DELETED, r.size if i == 0 else 0))
    p.purged = set() if err else set(oids)


def _purgeable(version: Optional[str]) -> bool:
    """An LFS object (a SHA-256): what ``lfs-files/batch`` purges. A git blob oid (40 hex) isn't."""
    return bool(version) and len(version) == 64


def _branches(hub: Hub, res: Result, p: _RepoPlan, execute: bool) -> None:
    purged = p.purged
    keep_refs = {ref: c for ref, c in p.refs.items() if ref not in p.doomed}
    held = set()
    for ref, commit in keep_refs.items():
        held |= set(hub.tree_versions(p.unit, commit).values())
    for branch in sorted(p.doomed):
        if branch == DEFAULT_BRANCH:
            continue
        files = hub.tree_versions(p.unit, p.refs[branch])
        orphans = sorted(v for v in files.values() if _purgeable(v) and v not in purged and v not in held)
        rec = {"repo": p.unit, "branch": branch}
        if orphans:
            res.branches.append({**rec, "decision": KEPT, "detail": f"{len(orphans)} objects at its head aren't staged"})
            continue
        if execute:
            try:
                hub.delete_branch(p.unit, branch)
            except WriteError as e:
                res.branches.append({**rec, "decision": FAILED, "detail": str(e)})
                continue
        res.branches.append({**rec, "decision": DELETED})


# --- the token and the CLI ----------------------------------------------------------

def token_scope(whoami: dict) -> tuple[str, list[str], list[str]]:
    """A token's ``whoami-v2`` answer → (role, the entities it's scoped to, its global permissions)."""
    tok = (whoami.get("auth") or {}).get("accessToken") or {}
    fg = tok.get("fineGrained") or {}
    entities = sorted({(s.get("entity") or {}).get("name", "?") for s in fg.get("scoped") or []})
    return tok.get("role", "?"), entities, sorted(fg.get("global") or [])


def check_token(whoami: dict, namespace: str) -> None:
    """Refuse a token that could write outside ``namespace``: only a fine-grained token scoped to it alone passes."""
    role, entities, _ = token_scope(whoami)
    if role != "fineGrained":
        raise ValueError(f"token role {role!r}: use a fine-grained token scoped to {namespace} only")
    if entities != [namespace]:
        raise ValueError(f"token scoped to {entities}, not exactly [{namespace!r}]")


def load_plan(path: str, namespace: str) -> tuple[list[str], list[str]]:
    """A dispatch's ``plan.json`` → its prefixes and exact objects, relative to ``namespace``; any item outside
    ``hf://<namespace>/`` refuses the plan."""
    plan = json.loads(open(path).read())
    root = f"hf://{namespace}/"
    out: tuple[list[str], list[str]] = ([], [])
    for i, key in enumerate(("sweep", "objects")):
        for item in plan.get(key) or []:
            if not item.startswith(root) or len(item) == len(root):
                raise ValueError(f"plan item {item!r} isn't under {root}")
            out[i].append(item[len(root):])
    return out


def load_reviewed(path: str) -> list[Reviewed]:
    """The review source's rows (``sweep_source.review_source``: ``path``, ``size``, ``version``)."""
    import pyarrow.parquet as pq
    t = pq.read_table(path, columns=["path", "size", "version"]).to_pylist()
    return [Reviewed(r["path"], int(r["size"]), r["version"]) for r in t]


def _cli():
    import os
    import sys

    from click import Path as PathType, group, option

    @group("hf-sweep")
    def cli() -> None:
        """hf's deletion executor (specs/hf-deletion.md phase 2): a reviewed plan deleted on the Hub. Dry run unless `-x`."""

    @cli.command("check-token")
    @option("-n", "--namespace", required=True, help="The one namespace the token may write")
    @option("-T", "--token-env", default="HF_SWEEP_TOKEN", show_default=True, help="The env var holding the write token")
    def check_token_cmd(namespace: str, token_env: str) -> None:
        """Read the token's scope (`whoami-v2`, values never printed); exit 1 unless it's fine-grained and scoped to
        NAMESPACE alone."""
        token = os.environ.get(token_env) or sys.exit(f"${token_env} unset")
        who = HfClient(token=token).get_json("/api/whoami-v2")
        role, entities, glob = token_scope(who)
        print(json.dumps({"user": who.get("name"), "role": role, "scoped": entities, "global": glob}))
        try:
            check_token(who, namespace)
        except ValueError as e:
            sys.exit(str(e))

    @cli.command("run")
    @option("-n", "--namespace", required=True, help="The namespace the plan is in; every item must be under hf://<it>/")
    @option("-o", "--out", type=PathType(dir_okay=False), help="Write the decision log (JSON) here; default stdout")
    @option("-p", "--plan", "plan_path", required=True, type=PathType(exists=True, dir_okay=False), help="The dispatch's plan.json")
    @option("-r", "--reviewed", required=True, type=PathType(exists=True, dir_okay=False), help="The review source's parquet (path, size, version)")
    @option("-T", "--token-env", default="HF_SWEEP_TOKEN", show_default=True, help="The env var holding the write token")
    @option("-x", "--execute", is_flag=True, help="Delete for real (default: a dry run that writes nothing to the Hub)")
    def run_cmd(namespace: str, out: Optional[str], plan_path: str, reviewed: str, token_env: str, execute: bool) -> None:
        """Check every reviewed object and (with `-x`) delete: bucket files, then each repo's commit, then purges,
        then branch deletes. Exit 1 when any delete failed."""
        token = os.environ.get(token_env) or sys.exit(f"${token_env} unset")
        client = HfClient(token=token)
        check_token(client.get_json("/api/whoami-v2"), namespace)
        prefixes, _ = load_plan(plan_path, namespace)
        rows = load_reviewed(reviewed)
        res = run(Hub(namespace, client, token), rows, prefixes, execute=execute)
        doc = json.dumps(res.as_json(), indent=2)
        if out:
            open(out, "w").write(doc + "\n")
        else:
            print(doc)
        print(json.dumps({"execute": execute, "freed": res.freed, "totals": res.totals()}), file=sys.stderr)
        if res.failed:
            sys.exit(1)

    return cli


cli = _cli()
