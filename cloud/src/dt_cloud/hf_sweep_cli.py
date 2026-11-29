"""`dt-cloud hf-sweep`: hf's deletion executor (`hf_sweep`) from the command line. Imports the executor (and through
it the `disk_tree` engine's Hub client) only inside its commands, so `dt_cloud.cli` loads without the engine."""

from __future__ import annotations

import json
import os
import sys
from typing import Optional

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
@option("-n", "--namespace", required=True, help="The namespace the plan is in; every item must be under hf://<it>/")
@option("-o", "--out", type=PathType(dir_okay=False), help="Write the decision log (JSON) here; default stdout")
@option("-p", "--plan", "plan_path", required=True, type=PathType(exists=True, dir_okay=False), help="The dispatch's plan.json")
@option("-r", "--reviewed", required=True, type=PathType(exists=True, dir_okay=False), help="The review source's parquet (path, size, version)")
@option("-T", "--token-env", default="HF_SWEEP_TOKEN", show_default=True, help="The env var holding the write token")
@option("-x", "--execute", is_flag=True, help="Delete for real (default: a dry run that writes nothing to the Hub)")
def run_cmd(namespace: str, out: Optional[str], plan_path: str, reviewed: str, token_env: str, execute: bool) -> None:
    """Check every reviewed object and (with `-x`) delete: bucket files, then each repo's commit, then purges,
    then branch deletes. Exit 1 when any delete failed."""
    from disk_tree.find.bulk_hf import HfClient

    from .hf_sweep import Hub, check_token, load_plan, load_reviewed, run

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
