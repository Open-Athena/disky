"""hf's job submitters (`job/hf-*-submit.sh`), run against a stub `dt-cloud`: what each hands `dt-cloud batch submit`."""

import json
import os
from pathlib import Path
from subprocess import run

import pytest

from disky_cloud.batch import unalerted

ROOT = Path(__file__).resolve().parents[2]
PROJECT = "oa-internal-450019"


@pytest.mark.parametrize("script, profile", [("hf-batch-submit.sh", "hf.yml"), ("hf-meta-submit.sh", "hf-meta.yml")])
def test_a_hand_submitted_head_publishes_to_the_scan_events(script: str, profile: str, tmp_path: Path) -> None:
    """Nothing waits on a head submitted by hand: its spec carries the scan events' notifications (the cron's get them
    from infra), so `dt-cloud batch submit` takes it as a scan head that alerts (`batch.unalerted`), detached (no `-w`)."""
    stub = tmp_path / "bin" / "dt-cloud"
    stub.parent.mkdir()
    stub.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$@" > "$OUT/args"\nfor a; do last=$a; done\ncp "$last" "$OUT/spec.json"\n')
    stub.chmod(0o755)
    out = run(["bash", str(ROOT / "job" / script)], capture_output=True, text=True, check=True, cwd=ROOT,
              env={"PATH": f"{stub.parent}:{os.environ['PATH']}", "OUT": str(tmp_path), "JOB_ID": "hf-scan-hand", "TMPDIR": str(tmp_path),
                   "DISKY_LABELS": "app=disky,deployment=hf"})
    args = (tmp_path / "args").read_text().splitlines()
    spec = json.loads((tmp_path / "spec.json").read_text())
    assert (out.stdout, args[:-1], Path(args[-1]).parent, spec["taskGroups"][0]["taskSpec"]["runnables"][0]["container"]["commands"],
            spec["notifications"], unalerted(spec)) == (
        "hf-scan-hand\n",
        ["batch", "submit", "-c", "scan", "-p", PROJECT, "-L", "us-central1", "hf-scan-hand"],
        tmp_path,
        ["scan", "head", f"/app/job/profiles/{profile}"],
        [{"pubsubTopic": f"projects/{PROJECT}/topics/hf-scan-events", "message": {"type": "JOB_STATE_CHANGED"}}],
        None,
    )


def test_the_dry_spec_is_the_cron_body_without_notifications(tmp_path: Path) -> None:
    """`PIN=1 DRY=1` (infra's cron body, to which `BatchSubmitCron(notify=…)` adds the notifications) carries none."""
    out = run(["bash", str(ROOT / "job" / "hf-batch-submit.sh")], capture_output=True, text=True, check=True, cwd=ROOT,
              env={"PATH": os.environ["PATH"], "PIN": "1", "DRY": "1", "TMPDIR": str(tmp_path), "DISKY_LABELS": "app=disky,deployment=hf"})
    assert sorted(json.loads(out.stdout)) == ["allocationPolicy", "labels", "logsPolicy", "taskGroups"]
