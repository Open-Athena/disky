from pathlib import Path
from runpy import run_path

import pytest
from click import ClickException


module = run_path(str(Path(__file__).resolve().parents[1] / "cf/sync-secrets"))


OUTPUTS = {
    "index_s3_access_key_id": "reader-id",
    "index_s3_secret_access_key": "reader-secret",
    "r2_s3_access_key_id": "publisher-id",
    "r2_s3_secret_access_key": "publisher-secret",
    "source_s3_access_key_id": "source-id",
    "source_s3_secret_access_key": "source-secret",
    "d1_publish_token": "d1-token",
    "job_pages_token": "pages-token",
}


def test_pages_gets_only_reader_secrets() -> None:
    assert module["pages_secrets"](OUTPUTS, "account", None) == {
        "STORE_ENDPOINT": "https://account.r2.cloudflarestorage.com",
        "STORE_ACCESS_KEY_ID": "reader-id",
        "STORE_SECRET_ACCESS_KEY": "reader-secret",
    }


def test_pages_gets_the_session_secret_only_when_asked() -> None:
    assert module["pages_secrets"](OUTPUTS, "account", "session") == {
        "SESSION_SECRET": "session",
        "STORE_ENDPOINT": "https://account.r2.cloudflarestorage.com",
        "STORE_ACCESS_KEY_ID": "reader-id",
        "STORE_SECRET_ACCESS_KEY": "reader-secret",
    }


def test_session_secret_comes_from_the_env_and_is_never_minted() -> None:
    assert module["session_secret"]({"R2_SITE_SESSION_SECRET": "ab" * 32}) == "ab" * 32
    for env in ({}, {"R2_SITE_SESSION_SECRET": ""}, {"R2_SITE_SESSION_SECRET": "ab" * 31}, {"R2_SITE_SESSION_SECRET": "AB" * 32}):
        with pytest.raises(ClickException, match="^R2_SITE_SESSION_SECRET is missing or not 64 hex digits$"):
            module["session_secret"](env)


def test_dev_vars_merge_keeps_other_lines() -> None:
    text = '# local dev\nDEV_EMAIL="dev@example.com"\nSTORE_SECRET_ACCESS_KEY="old"\nSESSION_SECRET="kept"\nSTORE_SECRET_ACCESS_KEY="older"\n'
    assert module["merge_dev_vars"](text, {"STORE_SECRET_ACCESS_KEY": "new", "STORE_ACCESS_KEY_ID": "reader-id"}) == (
        '# local dev\nDEV_EMAIL="dev@example.com"\nSTORE_SECRET_ACCESS_KEY="new"\nSESSION_SECRET="kept"\nSTORE_ACCESS_KEY_ID="reader-id"\n'
    )
    assert module["dev_var_names"](text) == {"DEV_EMAIL", "STORE_SECRET_ACCESS_KEY", "SESSION_SECRET"}


def test_dev_vars_merge_into_an_empty_file() -> None:
    assert module["merge_dev_vars"]("", {"A": "1", "B": 'q"uote'}) == 'A="1"\nB="q\\"uote"\n'


def checkers(dead: set[str]):
    calls: list[tuple] = []

    def s3_check(key_id: str, secret: str, account: str, bucket: str) -> str | None:
        calls.append(("s3", key_id, secret, account, bucket))
        return "InvalidAccessKeyId" if secret in dead else None

    def token_check(token: str, account: str) -> str | None:
        calls.append(("token", token, account))
        return "HTTP 401" if token in dead else None

    return calls, s3_check, token_check


def test_rejected_checks_exactly_what_will_be_written() -> None:
    calls, s3_check, token_check = checkers(set())
    pairs = {"index_s3": "index-bucket", "r2_s3": "index-bucket", "source_s3": "marin-na"}
    assert module["rejected"](OUTPUTS, "account", pairs, ["d1_publish_token", "job_pages_token"], s3_check, token_check) == []
    assert calls == [
        ("s3", "reader-id", "reader-secret", "account", "index-bucket"),
        ("s3", "publisher-id", "publisher-secret", "account", "index-bucket"),
        ("s3", "source-id", "source-secret", "account", "marin-na"),
        ("token", "d1-token", "account"),
        ("token", "pages-token", "account"),
    ]


def test_rejected_names_every_dead_output_without_its_value() -> None:
    _, s3_check, token_check = checkers({"source-secret", "d1-token"})
    pairs = {"index_s3": "index-bucket", "source_s3": "marin-na"}
    assert module["rejected"](OUTPUTS, "account", pairs, ["d1_publish_token"], s3_check, token_check) == [
        "source_s3_secret_access_key (InvalidAccessKeyId)",
        "d1_publish_token (HTTP 401)",
    ]


def test_job_gets_distinct_source_publisher_and_d1_credentials() -> None:
    assert module["job_secrets"]({
        "source_s3_access_key_id": "source-id", "source_s3_secret_access_key": "source-secret",
        "r2_s3_access_key_id": "publisher-id", "r2_s3_secret_access_key": "publisher-secret",
        "index_s3_access_key_id": "reader-id", "index_s3_secret_access_key": "reader-secret",
        "d1_publish_token": "d1-token",
    }) == {
        "SOURCE_ACCESS_KEY_ID": "source-id", "SOURCE_SECRET_ACCESS_KEY": "source-secret",
        "R2_ACCESS_KEY_ID": "publisher-id", "R2_SECRET_ACCESS_KEY": "publisher-secret",
        "CLOUDFLARE_API_TOKEN": "d1-token",
    }


@pytest.fixture
def oauth_client() -> dict:
    origins = ["https://r2.oa.dev", "https://dev.r2.oa.dev", "https://r2.oa-r2-usage.pages.dev", "http://localhost:3273", "http://127.0.0.1:3273"]
    return {"web": {
        "project_id": "oa-auth-509611", "client_id": "r2.apps.googleusercontent.com", "client_secret": "new-secret",
        "javascript_origins": origins, "redirect_uris": [origin + "/auth/google/callback" for origin in origins],
    }}


def test_oauth_secrets_are_validated_for_only_this_deployment(oauth_client: dict) -> None:
    assert module["oauth_secrets"](oauth_client) == {"GOOGLE_CLIENT_ID": "r2.apps.googleusercontent.com", "GOOGLE_CLIENT_SECRET": "new-secret"}


def test_other_apps_redirect_is_rejected(oauth_client: dict) -> None:
    oauth_client["web"]["redirect_uris"].append("https://cw-s3.oa.dev/auth/google/callback")
    with pytest.raises(ValueError, match="^OAuth origins and callbacks must match only this deployment$"):
        module["oauth_secrets"](oauth_client)


def test_wrong_auth_project_is_rejected(oauth_client: dict) -> None:
    oauth_client["web"]["project_id"] = "oa-internal-450019"
    with pytest.raises(ValueError, match="^OAuth client must use the OA auth project$"):
        module["oauth_secrets"](oauth_client)
