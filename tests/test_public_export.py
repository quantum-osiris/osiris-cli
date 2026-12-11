"""Public-export sanitization: secret-derived metadata is replaced, everything else is preserved byte-for-byte."""
from __future__ import annotations

import hashlib
import json

import pytest

from osiris_cli.public_export import (
    REDACTED,
    PublicExportError,
    build_manifest,
    export_json,
    is_secret_derived,
    sanitize,
    verify_manifest,
)

RECORD = {
    "window": "W1",
    "raw_counts_gz_sha256": "ab" * 32,
    "preregistration_md_sha256": "cd" * 32,
    "credential_provenance": {"channel": "ibm_quantum_platform", "credential_source": "env:IBM_QUANTUM_TOKEN",
                              "instance_alias": "open-instance", "key_created_at": None,
                              "key_file_sha256_prefix16": "0123456789abcdef"},
    "runs": [{"token_len": 44, "prompt_tokens": 12, "completion_tokens_len": 7}],
    "signing": {"public_key_sha256": "ef" * 32},
}


@pytest.mark.parametrize("key", ["key_file_sha256_prefix16", "token_sha256", "api_key_fingerprint", "token_len",
                                 "TOKEN_LENGTH", "secret_hash", "apikey_sha256", "password_digest", "credential_fp",
                                 "ibm_token_prefix8"])
def test_secret_derived_names(key):
    assert is_secret_derived(key)


@pytest.mark.parametrize("key", ["public_key_sha256", "pubkey_fingerprint", "qpy_sha256", "raw_counts_gz_sha256",
                                 "channel", "credential_source", "instance_alias", "key_created_at", "token",
                                 "prompt_tokens", "completion_tokens_len", "bundle_sha256"])
def test_non_secret_names(key):
    assert not is_secret_derived(key)


def test_sanitize_replaces_only_secret_derived_values():
    clean, changes = sanitize(RECORD)
    assert clean["credential_provenance"]["key_file_sha256_prefix16"] == REDACTED
    assert clean["runs"][0]["token_len"] == REDACTED
    assert {c["path"] for c in changes} == {"/credential_provenance/key_file_sha256_prefix16", "/runs[0]/token_len"}
    assert {c["original_type"] for c in changes} == {"str", "int"}
    for keep in ("window", "raw_counts_gz_sha256", "preregistration_md_sha256", "signing"):
        assert clean[keep] == RECORD[keep]
    assert clean["credential_provenance"]["key_created_at"] is None
    assert list(clean) == list(RECORD)
    again, more = sanitize(clean)
    assert again == clean and more == []


def test_export_is_deterministic_new_file_with_auditable_manifest(tmp_path):
    src = tmp_path / "private" / "window_record.json"
    src.parent.mkdir()
    src.write_text(json.dumps(RECORD), encoding="utf-8")
    before = src.read_bytes()
    e1 = export_json(src, tmp_path / "public" / "W1_window_record.public.json")
    e2 = export_json(src, tmp_path / "public2" / "W1_window_record.public.json")
    assert src.read_bytes() == before
    assert e1["output_sha256"] == e2["output_sha256"]
    assert e1["source_sha256"] == hashlib.sha256(before).hexdigest()
    assert e1["source"] == "window_record.json" and str(tmp_path) not in json.dumps(e1)
    out_text = (tmp_path / "public" / "W1_window_record.public.json").read_text(encoding="utf-8")
    assert "0123456789abcdef" not in out_text
    manifest = build_manifest([e1])
    assert verify_manifest(manifest, tmp_path / "public") == []
    (tmp_path / "public" / "W1_window_record.public.json").write_text(json.dumps(RECORD), encoding="utf-8")
    problems = verify_manifest(manifest, tmp_path / "public")
    assert any("hash differs" in p for p in problems) and any("secret-derived" in p for p in problems)
    assert verify_manifest({**manifest, "ruleset": "v0"}, tmp_path / "public")[0].startswith("unknown manifest")


def test_export_refuses_to_overwrite_source(tmp_path):
    src = tmp_path / "r.json"
    src.write_text("{}", encoding="utf-8")
    with pytest.raises(PublicExportError):
        export_json(src, src)
