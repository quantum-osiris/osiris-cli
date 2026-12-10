"""P0-09: verify the operator's hybrid key pair (Ed25519 + ML-DSA-65) without regenerating it,
writing anything or exposing private material, and say plainly that it is software-backed."""
from __future__ import annotations

import hashlib
import json
import os

import pytest

pytest.importorskip("cryptography.hazmat.primitives.asymmetric.mldsa")

from osiris_cli import pqc_enclave as pe  # noqa: E402


@pytest.fixture
def enclave(tmp_path):
    d = tmp_path / "enclave"
    pe.setup_local_keys(str(d), confirm=lambda prompt: True)
    return d


def _snapshot(d):
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(d.iterdir())}


def test_a_healthy_key_pair_verifies_and_nothing_changes(enclave):
    before = _snapshot(enclave)
    rep = pe.verify_enclave(str(enclave))
    assert rep["verdict"] == "VERIFIED", rep["problems"]
    assert rep["key_storage"] == "SOFTWARE_SEED_FILES" and rep["hardware_backed"] is False
    assert all(rep["checks"].values()) and set(rep["checks"]) >= {
        "Ed25519 signs and verifies", "ML-DSA-65 signs and verifies",
        "Ed25519 rejects a changed message", "ML-DSA-65 rejects a changed message", "keys are the trusted keys"}
    assert _snapshot(enclave) == before and not (enclave / "consumed_grants.jsonl").exists()


def test_no_private_byte_appears_in_the_report_or_the_output(enclave, capsys):
    secrets = [(enclave / n).read_bytes() for n in ("operator_ed25519.key", "operator_mldsa65.key")]
    rc = pe.main(["verify", "--enclave-dir", str(enclave)])
    out = capsys.readouterr().out
    dumped = json.dumps(pe.verify_enclave(str(enclave)))
    assert rc == 0 and "VERIFIED" in out and "hardware-backed: no" in out
    for raw in secrets:
        for form in (raw.hex(), raw.hex().upper()):
            assert form not in out and form not in dumped
            assert form[:16] not in out and form[:16] not in dumped


def test_missing_keys_are_reported_not_created(tmp_path):
    d = tmp_path / "none"
    rep = pe.verify_enclave(str(d))
    assert rep["verdict"] == "NOT_SET_UP" and not d.exists()


def test_a_key_pair_that_is_not_the_trusted_one_fails(enclave, tmp_path):
    other = tmp_path / "other"
    pe.setup_local_keys(str(other), confirm=lambda prompt: True)
    (enclave / "trusted_operator_keys.json").write_bytes((other / "trusted_operator_keys.json").read_bytes())
    rep = pe.verify_enclave(str(enclave))
    assert rep["verdict"] == "FAILED" and rep["checks"]["keys are the trusted keys"] is False


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_a_readable_private_key_fails_before_it_is_loaded(enclave):
    os.chmod(enclave / "operator_mldsa65.key", 0o644)
    rep = pe.verify_enclave(str(enclave))
    assert rep["verdict"] == "FAILED" and rep["checks"]["operator_mldsa65.key owner-only"] is False
    assert "keys are the trusted keys" not in rep["checks"]
