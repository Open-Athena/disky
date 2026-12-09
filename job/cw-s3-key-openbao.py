#!/usr/bin/env -S uv run --script
# /// script
# dependencies = ["click", "boto3", "pyyaml"]
# ///
"""Mint a CoreWeave AI Object Storage key through OpenBao and install it as cw's scan key, printing no value.

The incident of 2026-12-07 revoked every static CoreWeave key; OpenBao (openbao.oa.dev, marin's) is now how keys
are issued. `bao login -no-print -method=oidc role=human-s3` first (a browser sign-in as your @openathena.ai
account; the CLI keeps its token). This then reads an OIDC token for `-r` (`cw-human`: one that
names your OpenBao identity) with that login, exchanges it at CoreWeave
(`POST /v1/cwobject/temporary-credentials/oidc`, at most 12 h), checks the key lists every bucket the scan profile
(`-s`) names (what each `list <bucket>` step needs; `ListBuckets` is reported, not required: the scan's
`bucket-check` is a soft side step, and OpenBao's policy may not grant it), and only then adds it as the next versions of Secret Manager `cw-s3-access-key-id` / `cw-s3-secret-access-key`, which the scans and sweeps
read. A stopgap: the key acts as you (so do the scans and any /staged sweep while it lives) and expires within
12 h; cw's own per-run mint replaces it. Mint right before submitting a scan: recent scans took 2.5–4.1 h end to end,
and their last CoreWeave read (`soft-delete`) comes at the end.
"""

from json import dumps, loads
import os
from pathlib import Path
from subprocess import run
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from click import ClickException, command, echo, option

CW_API = "https://api.coreweave.com/v1/cwobject/temporary-credentials/oidc"
CW_ORG = "208261"
CW_ENDPOINT = "https://cwobject.com"
SECRETS = ("cw-s3-access-key-id", "cw-s3-secret-access-key")
SCAN_PROFILE = Path(__file__).resolve().parent / "profiles" / "cw.yml"
USER_AGENT = "disky-cw-key/1.0"  # Cloudflare in front of api.coreweave.com refuses urllib's default (error 1010)
GCLOUD_PYTHON = Path("/opt/homebrew/opt/python@3.12/bin/python3.12")


def err(*args) -> None:
    echo(" ".join(str(a) for a in args), err=True)


def first(mapping: dict, keys: tuple[str, ...]) -> str | None:
    for k in keys:
        v = mapping.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


def oidc_token(role: str) -> str:
    env = {**os.environ, "BAO_ADDR": os.environ.get("BAO_ADDR") or "https://openbao.oa.dev"}
    r = run(["bao", "read", "-field=token", f"identity/oidc/token/{role}"], capture_output=True, text=True, env=env)
    if r.returncode != 0 or not r.stdout.strip():
        raise ClickException(f"`bao read identity/oidc/token/{role}` failed (exit {r.returncode}): {r.stderr.strip()[-500:]}"
                             "\nLog in first: bao login -no-print -method=oidc role=human-s3")
    return r.stdout.strip()


def exchange(token: str, duration: int, org: str) -> tuple[str, str, str]:
    body = dumps({"oidcToken": token, "orgId": org, "durationSeconds": duration}).encode()
    req = Request(CW_API, data=body, method="POST", headers={"Content-Type": "application/json", "Accept": "application/json", "User-Agent": USER_AGENT})
    try:
        with urlopen(req, timeout=30) as resp:
            payload = loads(resp.read())
    except HTTPError as e:
        text = e.read().decode(errors="replace").replace(token, "<oidc token>")
        raise ClickException(f"CoreWeave exchange: HTTP {e.code}: {text[:500]}")
    nested = payload.get("credentials") or payload.get("Credentials")
    cred = nested if isinstance(nested, dict) else payload
    key_id = first(cred, ("accessKeyId", "access_key_id", "AccessKeyId"))
    secret = first(cred, ("secretKey", "secretAccessKey", "secret_access_key", "SecretAccessKey"))
    if not key_id or not secret:
        raise ClickException(f"CoreWeave exchange returned no key (fields: {sorted(cred)})")
    if first(cred, ("sessionToken", "session_token", "SessionToken")) or first(payload, ("sessionToken", "SessionToken")):
        raise ClickException("CoreWeave returned a session token, which cw's jobs don't pass; not installing")
    expiry = first(cred, ("expiry", "expiration", "expiresAt", "expires_at", "Expiration")) \
        or first(payload, ("expiry", "expiration", "expiresAt", "expires_at", "Expiration")) or "none stated"
    return key_id, secret, expiry


def profile_buckets(profile: Path) -> list[str]:
    """The `s3://` sources' buckets at `CW_ENDPOINT` in a scan profile."""
    from yaml import safe_load
    sources = safe_load(profile.read_text()).get("sources") or []
    return [s["uri"].removeprefix("s3://").split("/", 1)[0] for s in sources
            if s.get("uri", "").startswith("s3://") and s.get("endpoint", CW_ENDPOINT) == CW_ENDPOINT]


def check(key_id: str, secret: str, buckets: list[str]) -> dict[str, str]:
    """`ListBuckets` and each bucket's `ListObjectsV2` → "ok" or the error code."""
    from boto3 import client
    from botocore.config import Config
    from botocore.exceptions import ClientError
    s3 = client("s3", endpoint_url=CW_ENDPOINT, region_name="us-east-1", aws_access_key_id=key_id,
                aws_secret_access_key=secret, config=Config(s3={"addressing_style": "virtual"}, retries={"max_attempts": 3}))
    calls = {"ListBuckets": lambda: s3.list_buckets()} | {
        f"ListObjectsV2 {b}": (lambda b=b: s3.list_objects_v2(Bucket=b, MaxKeys=1)) for b in buckets}
    out = {}
    for name, call in calls.items():
        try:
            call()
            out[name] = "ok"
        except ClientError as e:
            out[name] = e.response.get("Error", {}).get("Code") or type(e).__name__
    return out


@command
@option('-d', '--duration', type=int, default=43200, show_default=True, help="Requested lifetime, seconds (CoreWeave allows 0–43200)")
@option('-n', '--dry-run', is_flag=True, help="Mint and check a key, install nothing")
@option('-o', '--org', default=CW_ORG, show_default=True, help="CoreWeave organization id")
@option('-p', '--project', default="oa-internal-450019", show_default=True, help="Secret Manager project")
@option('-r', '--role', default="cw-human", show_default=True, help="OpenBao identity OIDC role")
@option('-s', '--scan-profile', type=Path, default=SCAN_PROFILE, show_default=True, help="Scan profile whose buckets the key must list")
def main(
    duration: int,
    dry_run: bool,
    org: str,
    project: str,
    role: str,
    scan_profile: Path,
) -> None:
    """Mint a CoreWeave key through OpenBao and install it as cw's scan key (no value printed)."""
    buckets = profile_buckets(scan_profile)
    if not buckets:
        raise ClickException(f"{scan_profile}: no s3:// sources at {CW_ENDPOINT}")
    token = oidc_token(role)
    key_id, secret, expiry = exchange(token, duration, org)
    del token
    err(f"minted a CoreWeave key ({duration}s requested; expiry: {expiry})")
    try:
        results = check(key_id, secret, buckets)
    except Exception as e:
        raise ClickException(f"the new key's check errored ({type(e).__name__}): {str(e).replace(secret, '<secret>').replace(key_id, '<key id>')[:300]}")
    for name, result in results.items():
        err(f"  {name}: {result}")
    refused = [b for b in buckets if results[f"ListObjectsV2 {b}"] != "ok"]
    if refused:
        raise ClickException(f"the key can't list {len(refused)} of the profile's {len(buckets)} buckets; not installing")
    err(f"checked: lists all {len(buckets)} of the profile's buckets")
    if dry_run:
        err("dry run: nothing installed")
        return
    env = dict(os.environ)
    if "CLOUDSDK_PYTHON" not in env and GCLOUD_PYTHON.exists():
        env["CLOUDSDK_PYTHON"] = str(GCLOUD_PYTHON)
    for name, value in zip(SECRETS, (key_id, secret)):
        r = run(["gcloud", "secrets", "versions", "add", name, "--data-file=-", "--project", project, "--format=value(name)"],
                input=value, capture_output=True, text=True, env=env)
        if r.returncode != 0:
            raise ClickException(f"`gcloud secrets versions add {name}` failed: {r.stderr.strip()[-500:]}")
        err(f"installed {name} version {r.stdout.strip().rsplit('/', 1)[-1]}")


if __name__ == "__main__":
    main()
