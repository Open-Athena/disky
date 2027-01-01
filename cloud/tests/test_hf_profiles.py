"""hf's scan profiles (`job/profiles/hf.yml`, `hf-meta.yml`) against what the site (`site/wrangler.toml`) and the GCP stack
(`infra/gcp/__main__.py`, read as text) name. Deployment-specific, and they need `disky_cloud`, so they live in the dt-cloud suite
rather than `infra/tests` (whose env doesn't install it)."""
import json
import re
import tomllib
from pathlib import Path

from disky_cloud.scan_profile import load

REPO = Path(__file__).resolve().parents[2]
INFRA = REPO / "infra"


def test_scan_profile_matches_the_site_and_the_stack():
    """The DAG's profile (job/profiles/hf.yml) names what the site and the GCP stack do: the site's D1 and static-names
    generation (`site/wrangler.toml`), only secrets this stack creates, each redacted by the scan-run profile, and the
    stack's data bucket and job account."""
    p = load(str(REPO / "job" / "profiles" / "hf.yml"))
    w = tomllib.loads((REPO / "site" / "wrangler.toml").read_text())
    [db] = w["d1_databases"]
    assert (p.env["D1_DB_ID"], p.env["D1_DB_NAME"], p.opts("static-names")["current_key"]) == (db["database_id"], db["database_name"], w["vars"]["STATIC_CURRENT_KEY"])
    assert p.opts("age-store")["store"] == f"r2://{w['vars']['STORE_BUCKET']}/{w['vars']['AGE_STORE_PREFIX']}"
    block = re.search(r"^HF_SECRETS = \[\n(.*?)^\]", (INFRA / "gcp" / "__main__.py").read_text(), re.M | re.S).group(1)
    stack_secrets = re.findall(r'^    "([a-z0-9-]+)",', block, re.M)
    assert len(stack_secrets) == 12
    source_secrets = {k: v for s in p.sources for k, v in s.secrets.items()}
    assert source_secrets == {"HF_LFS_TOKEN": "hf-usage-hf-lfs-token"}
    assert set(p.secrets.values()) | set(source_secrets.values()) <= set(stack_secrets)
    redacted = json.loads((REPO / "job" / "hf-scan-runs.json").read_text())["secrets"]
    assert set(p.secrets) | set(source_secrets) <= set(redacted)
    assert (p.data, p.work, p.executor.service_account) == (
        "gs://oa-hf-usage-data", "gs://oa-hf-usage-data/nf", "hf-usage-job@oa-internal-450019.iam.gserviceaccount.com")


def test_meta_profile_matches_the_site_and_the_stack():
    """The meta store's profile (job/profiles/hf-meta.yml) scans the stack's own data bucket and the site's R2 bucket
    into the store `STORES_JSON` names (its static-names generation, both envs), with the site's D1 and only secrets
    this stack creates, each (source secrets too) redacted by the scan-run profile."""
    p = load(str(REPO / "job" / "profiles" / "hf-meta.yml"))
    w = tomllib.loads((REPO / "site" / "wrangler.toml").read_text())
    [db] = w["d1_databases"]
    assert (p.store, p.env["D1_DB_ID"], p.env["D1_DB_NAME"]) == ("meta", db["database_id"], db["database_name"])
    for env in (w["vars"], w["env"]["preview"]["vars"]):
        assert env["STORES_EXTRA"] == "meta"
        meta = json.loads(env["STORES_JSON"])["meta"]["vars"]
        assert (meta["STATIC_CURRENT_KEY"], meta["SNAPSHOTS_SUBDIR"], meta["STORE_BUCKETS"], meta["STORE_PREFIXES"]) == (
            p.opts("static-names")["current_key"], "meta", "oa-hf-usage-data,oa-hf-usage-index", "meta-l2/,snapshots/meta/")
        assert meta["PATH_STORE"] == "intervals"
        assert p.opts("interval-store")["store"] + "/interval-store" == f"r2://{meta['STORE_BUCKET']}/{meta['INTERVAL_STORE_PREFIX']}"
        assert p.opts("age-store")["store"] == f"r2://{meta['STORE_BUCKET']}/{meta['AGE_STORE_PREFIX']}"
    assert [s.uri for s in p.sources] == ["gcs://oa-hf-usage-data", "r2://oa-hf-usage-index"]
    block = re.search(r"^HF_SECRETS = \[\n(.*?)^\]", (INFRA / "gcp" / "__main__.py").read_text(), re.M | re.S).group(1)
    stack_secrets = set(re.findall(r'^    "([a-z0-9-]+)",', block, re.M))
    source_secrets = {k: v for s in p.sources for k, v in s.secrets.items()}
    assert set(p.secrets.values()) | set(source_secrets.values()) <= stack_secrets
    redacted = json.loads((REPO / "job" / "hf-scan-runs.json").read_text())["secrets"]
    assert set(p.secrets) | set(source_secrets) <= set(redacted)
    assert (p.data, p.work, p.executor.service_account) == (
        "gs://oa-hf-usage-data", "gs://oa-hf-usage-data/nf", "hf-usage-job@oa-internal-450019.iam.gserviceaccount.com")
