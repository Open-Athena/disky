"""`dt-cloud hf-sweep`: hf's deletion executor (`hf_sweep`) from the command line. Imports the executor (and through
it the `disk_tree` engine's Hub client) only inside its commands, so `dt_cloud.cli` loads without the engine."""

from __future__ import annotations

import json
import os
import sys
from typing import Optional

from click import Path as PathType, argument, group, option


@group("hf-sweep")
def cli() -> None:
    """hf's deletion executor (specs/hf-deletion.md phase 2): a reviewed plan deleted on the Hub. Dry run unless `-x`."""


@cli.command("check-token")
@option("-n", "--namespace", required=True, help="The one namespace the token may write")
@option("-T", "--token-env", default="HF_SWEEP_TOKEN", show_default=True, help="The env var holding the write token")
def check_token_cmd(namespace: str, token_env: str) -> None:
    """Read the token's scope (`whoami-v2`, values never printed); exit 1 unless it's fine-grained and scoped to
    NAMESPACE alone."""
    from disk_tree.find.bulk_hf import HfClient

    from .hf_sweep import check_token, token_scope

    token = os.environ.get(token_env) or sys.exit(f"${token_env} unset")
    who = HfClient(token=token).get_json("/api/whoami-v2")
    role, entities, glob = token_scope(who)
    print(json.dumps({"user": who.get("name"), "role": role, "scoped": entities, "global": glob}))
    try:
        check_token(who, namespace)
    except ValueError as e:
        sys.exit(str(e))


@cli.command("run")
@option("-d", "--date", required=True, help="The dispatch's scan id: what an item staged with no `as_of` is reviewed at")
@option("-I", "--interval-store", envvar="SWEEP_INTERVAL_STORE", help="The review source: the store holding `interval-store/` (e.g. r2://<bucket>)")
@option("-n", "--namespace", required=True, help="The namespace the plan is in (its `bucket`)")
@option("-r", "--reviewed", type=PathType(exists=True, dir_okay=False), help="Read the reviewed objects from this parquet (path, size, version) instead of the interval store")
@option("-T", "--token-env", default="HF_SWEEP_TOKEN", show_default=True, help="The env var holding the write token")
@option("-x", "--execute", is_flag=True, help="Delete for real (default: a dry run that writes nothing to the Hub)")
@argument("run_dir", type=PathType(exists=True, file_okay=False))
def run_cmd(
    date: str,
    interval_store: Optional[str],
    namespace: str,
    reviewed: Optional[str],
    token_env: str,
    execute: bool,
    run_dir: str,
) -> None:
    """RUN_DIR/plan.json's objects checked against the review and (with `-x`) deleted: bucket files, then each repo's
    commit, then purges, then branch deletes. Writes RUN_DIR/decisions.json and RUN_DIR/<deleted|would-delete>-summary.json
    (what the site reflects into the run's record). Exit 1 when any delete failed."""
    import time
    from pathlib import Path

    from disk_tree.find.bulk_hf import HfClient

    from .hf_sweep import Hub, check_token, load_plan, load_reviewed, review, run, summary

    if not (reviewed or interval_store):
        sys.exit("no review source: -I STORE (or $SWEEP_INTERVAL_STORE), or -r PARQUET")
    token = os.environ.get(token_env) or sys.exit(f"${token_env} unset")
    client = HfClient(token=token)
    check_token(client.get_json("/api/whoami-v2"), namespace)
    out = Path(run_dir)
    plan = load_plan(str(out / "plan.json"), namespace)
    rows = load_reviewed(reviewed) if reviewed else review(plan, date, interval_store, run_dir)
    res = run(Hub(namespace, client, token), rows, plan.sweep, execute=execute)
    (out / "decisions.json").write_text(json.dumps(res.as_json(), indent=2) + "\n")
    s = summary(res, plan, int(time.time()))
    (out / f"{'deleted' if execute else 'would-delete'}-summary.json").write_text(json.dumps(s, indent=2) + "\n")
    print(json.dumps({k: v for k, v in s.items() if k != "bands"}))
    if res.failed:
        sys.exit(1)
