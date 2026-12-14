"""Credential broker: named scopes, no values in logs, no wildcard scope."""

import json

import pytest

from osiris_cli import credential_broker as cb

FAKE = {
    "GITHUB_TOKEN": "ghp_fake_github_value_123",
    "GEMINI_API_KEY": "fake-gemini-value-456",
    "OPENAI_API_KEY": "sk-fake-openai-789",
    "UNRELATED": "not-scoped-value",
}


@pytest.fixture
def env_file(tmp_path):
    path = tmp_path / ".env.local"
    path.write_text("\n".join(f"{k}={v}" for k, v in FAKE.items()) + "\n", encoding="utf-8")
    return path


def broker(env_file, tmp_path, **kw):
    return cb.CredentialBroker(env_file, receipt_path=tmp_path / "access.jsonl", **kw)


def test_describe_and_repr_never_contain_values(env_file, tmp_path):
    b = broker(env_file, tmp_path)
    text = repr(b) + " " + str(b.describe()) + " " + cb.describe_file(env_file)
    for value in FAKE.values():
        assert value not in text
    assert "GITHUB_TOKEN" in text and "LEN" in text


def test_scope_grants_only_named_credentials(env_file, tmp_path):
    b = broker(env_file, tmp_path)
    assert b.get("GITHUB_TOKEN", "github") == FAKE["GITHUB_TOKEN"]
    with pytest.raises(cb.CredentialError) as exc:
        b.get("OPENAI_API_KEY", "github")
    assert exc.value.code == "SCOPE_DENIED"
    with pytest.raises(cb.CredentialError) as exc:
        b.get("GITHUB_TOKEN", "all")
    assert exc.value.code == "UNKNOWN_SCOPE"


def test_child_env_is_scope_limited(env_file, tmp_path):
    b = broker(env_file, tmp_path)
    assert b.child_env("github") == {"GITHUB_TOKEN": FAKE["GITHUB_TOKEN"]}
    assert b.child_env("gemini") == {"GEMINI_API_KEY": FAKE["GEMINI_API_KEY"]}
    assert "OPENAI_API_KEY" not in b.child_env("github")


def test_receipt_has_no_value(env_file, tmp_path):
    b = broker(env_file, tmp_path)
    b.get("GITHUB_TOKEN", "github")
    text = (tmp_path / "access.jsonl").read_text(encoding="utf-8")
    assert FAKE["GITHUB_TOKEN"] not in text
    row = json.loads(text.strip())
    assert row["name"] == "GITHUB_TOKEN" and row["scope"] == "github"
    assert len(row["sha256_10"]) == 10


def test_wildcard_scope_is_refused(env_file, tmp_path):
    with pytest.raises(cb.CredentialError) as exc:
        broker(env_file, tmp_path, scopes={"all": ("GITHUB_TOKEN",)})
    assert exc.value.code == "WILDCARD_SCOPE_REFUSED"


def test_malformed_duplicate_and_missing_are_refused(tmp_path):
    bad = tmp_path / "bad.env"
    bad.write_text("NOT A LINE\n", encoding="utf-8")
    with pytest.raises(cb.CredentialError) as exc:
        cb.CredentialBroker(bad, receipt_path=tmp_path / "r1.jsonl")
    assert exc.value.code == "MALFORMED_LINE"
    dup = tmp_path / "dup.env"
    dup.write_text("A=1\nA=2\n", encoding="utf-8")
    with pytest.raises(cb.CredentialError) as exc:
        cb.CredentialBroker(dup, receipt_path=tmp_path / "r2.jsonl")
    assert exc.value.code == "DUPLICATE_KEY"
    with pytest.raises(cb.CredentialError) as exc:
        cb.CredentialBroker(tmp_path / "missing.env")
    assert exc.value.code == "ENV_FILE_MISSING"


def test_cli_describe_never_prints_a_value(env_file, capsys):
    assert cb.main(["--env-file", str(env_file), "--describe"]) == 0
    out = capsys.readouterr().out
    for value in FAKE.values():
        assert value not in out
