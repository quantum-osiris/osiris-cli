"""RC1 Work Package 2 & 3 — Independent RFC 8785 Conformance & Native Capsule CLI Tests."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import rfc8785

from osiris_cli import execution_capsule, orchestration_departments


def test_rfc8785_package_provenance_and_spec() -> None:
    """Verify rfc8785 is a real installed package with a valid ModuleSpec (__spec__)."""
    spec = importlib.util.find_spec("rfc8785")
    assert spec is not None
    assert spec.origin is not None
    assert getattr(rfc8785, "__version__", None) == "0.1.4"


def test_rfc8785_utf16_key_ordering() -> None:
    """RFC 8785 Section 3.2.3 UTF-16 code-unit sorting vector (supplementary plane before U+FB33)."""
    grinning_face = json.loads('"\\ud83d\\ude00"')  # U+1F600 -> UTF-16 [0xD83D, 0xDE00]
    payload = {
        "\u20ac": "Euro Sign",
        "\r": "Carriage Return",
        "\ufb33": "Hebrew Letter Dalet With Dagesh",
        "1": "One",
        grinning_face: "Emoji: Grinning Face",
        "\u0080": "Control",
        "\u00f6": "Latin Small Letter O With Diaeresis",
    }
    expected_key_order = ["\r", "1", "\u0080", "\u00f6", "\u20ac", grinning_face, "\ufb33"]
    upstream_bytes = rfc8785.dumps(payload)
    capsule_str = execution_capsule.jcs_canonicalize(payload)
    dept_bytes = orchestration_departments.jcs_bytes(payload)

    assert upstream_bytes == capsule_str.encode("utf-8")
    assert upstream_bytes == dept_bytes
    parsed_keys = list(json.loads(upstream_bytes.decode("utf-8")).keys())
    assert parsed_keys == expected_key_order


def test_rfc8785_ieee754_numbers_negative_zero_and_exponents() -> None:
    """RFC 8785 Section 3.2.2.3 / ECMA-262 IEEE-754 numeric formatting, -0.0, and exponent notation."""
    cases = [
        (-0.0, "0"),
        (0.0, "0"),
        (3600.0, "3600"),
        (4.50, "4.5"),
        (2e-3, "0.002"),
        (1e-6, "0.000001"),
        (1e-7, "1e-7"),
        (1e20, "100000000000000000000"),
        (1e21, "1e+21"),
        (333333333.33333329, "333333333.3333333"),
        (5e-324, "5e-324"),
        (1.7976931348623157e+308, "1.7976931348623157e+308"),
    ]
    for number, expected in cases:
        assert rfc8785.dumps(number).decode("utf-8") == expected
        assert execution_capsule.jcs_canonicalize(number) == expected


def test_rfc8785_unicode_edge_cases_and_control_escapes() -> None:
    """RFC 8785 Section 3.2.2.2 control characters and Unicode escaping."""
    payload = {
        "controls": "\x00\x08\x09\x0a\x0c\x0d\x1f\"\\/",
        "unicode": "ΔNA::}{::LANG 🧬⚛️",
    }
    expected = '{"controls":"\\u0000\\b\\t\\n\\f\\r\\u001f\\"\\\\/","unicode":"ΔNA::}{::LANG 🧬⚛️"}'
    assert rfc8785.dumps(payload).decode("utf-8") == expected
    assert execution_capsule.jcs_canonicalize(payload) == expected


def test_rfc8785_duplicate_key_and_invalid_input_rejection() -> None:
    """Strict parsing boundary rejects duplicate keys, NaN/Infinity, and unpaired UTF-16 surrogates."""
    with pytest.raises(ValueError, match="Duplicate object key"):
        execution_capsule.parse_json_strict('{"a":1,"a":2}')

    with pytest.raises(ValueError, match="Non-standard JSON constant"):
        execution_capsule.parse_json_strict('{"a":NaN}')

    for invalid_num in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(Exception):
            rfc8785.dumps({"x": invalid_num})
        with pytest.raises(TypeError):
            execution_capsule.jcs_canonicalize({"x": invalid_num})

    unpaired_surrogate = "\ud800"
    with pytest.raises(Exception):
        rfc8785.dumps({"s": unpaired_surrogate})
    with pytest.raises(TypeError):
        execution_capsule.jcs_canonicalize({"s": unpaired_surrogate})


def test_openqasm_subset_rejects_unsupported_programs() -> None:
    assert execution_capsule.parse_openqasm3_subset("OPENQASM 3.0;\nqubit[1] q; x q[0];")[1] == ["x q[0]"]
    for bad in (
        "OPENQASM 3.0;\nqubit[2] q;\nccx q[0], q[1], q[0];",
        "OPENQASM 3.0;\nqubit[17] q;",
        "OPENQASM 3.0;\nqubit[2] q;\nh q[2];",
        "OPENQASM 3.0;\nqubit[2] q;\nfoo q[0];",
    ):
        with pytest.raises(ValueError):
            execution_capsule.parse_openqasm3_subset(bad)


def test_subprocess_execution_and_capsule_roundtrip_outside_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify subprocess execution and CLI capsule/receipt roundtrip from an isolated working directory."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path / ".osiris"))
    pythonpath = os.pathsep.join(
        path for path in (str(Path(__file__).resolve().parents[1]), os.environ.get("PYTHONPATH", "")) if path
    )
    monkeypatch.setenv("PYTHONPATH", pythonpath)
    pub_pem, priv_pem = execution_capsule.generate_ed25519_keypair_pem(
        hashlib.sha256(b"osiris-rc1-pytest-seed").digest()
    )
    qasm = 'OPENQASM 3.0;\ninclude "stdgates.inc";\nqubit[2] q;\nbit[2] c;\nh q[0];\ncx q[0], q[1];\nc = measure q;'
    source = "organism RC1_Bell { qreg q[2]; h q[0]; cx q[0], q[1]; }"
    req = {
        "schema_version": "osiris.execution-request.v1",
        "request_id": "req-rc1-bell-001",
        "template_id": "bell-2q",
        "source": source,
        "source_sha256": execution_capsule.sha256_hex(source),
        "qasm": qasm,
        "qasm_sha256": execution_capsule.sha256_hex(qasm),
        "num_qubits": 2,
        "shots": 1024,
        "seed": 42,
        "hardware": False,
        "requested_capabilities": ["sim:local"],
        "noise": {"depolarizing": 0, "dephasing": 0, "readout": 0},
    }
    preimage = {
        "schema_version": "osiris.execution-capsule.v1",
        "canonicalization": "RFC-8785-JCS",
        "issuer": "quantum-ide-rc1",
        "issued_at": "2026-11-30T12:00:00.000Z",
        "expires_at": "2027-11-30T12:00:00.000Z",
        "nonce": "rc1-nonce-0001",
        "scope": "local:cli-sim",
        "handoff_reason": "USER_REQUESTED_CLI",
        "request": req,
    }
    preimage_json = execution_capsule.jcs_canonicalize(preimage)
    cap_sha = execution_capsule.sha256_hex(preimage_json)
    sig_hex = execution_capsule.sign_ed25519_pem_message(preimage_json, priv_pem)
    cap = {
        **preimage,
        "capsule_id": cap_sha,
        "capsule_sha256": cap_sha,
        "signature": {
            "status": "SIGNED",
            "algorithm": "Ed25519",
            "key_id": "osiris-rc1-key-1",
            "public_key_pem": pub_pem,
            "signature_hex": sig_hex,
        },
        "cli_command": f"osiris run --capsule {cap_sha}",
    }
    cap_path = tmp_path / "capsule.json"
    out_path = tmp_path / "bundle.json"
    key_path = tmp_path / "signer.pem"
    pub_path = tmp_path / "signer.pub.pem"
    cap_path.write_text(json.dumps(cap, indent=2), encoding="utf-8")
    key_path.write_text(priv_pem, encoding="utf-8")
    pub_path.write_text(pub_pem, encoding="utf-8")

    # Run via subprocess with cwd=tmp_path (outside repository working directory)
    proc_verify_cap = subprocess.run(
        [sys.executable, "-m", "osiris_cli.osiris_repl", "verify-capsule", str(cap_path)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=True,
    )
    verify_cap_out = json.loads(proc_verify_cap.stdout)
    assert verify_cap_out["ok"] is True
    assert verify_cap_out["allowed_to_execute"] is True
    assert verify_cap_out["capsule_sha256"] == cap_sha
    assert verify_cap_out["signature_validity"] == "SIGNATURE_VALID"

    proc_run = subprocess.run(
        [
            sys.executable,
            "-m",
            "osiris_cli.osiris_repl",
            "run",
            "--capsule",
            str(cap_path),
            "--out",
            str(out_path),
            "--sign-key",
            str(key_path),
            "--pub-key",
            str(pub_path),
            "--key-id",
            "osiris-rc1-node-beta",
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=True,
    )
    run_out = json.loads(proc_run.stdout)
    assert run_out["ok"] is True
    assert run_out["receipt_bundle"]["receipt"]["compiler_passes"] == []

    proc_verify_rec = subprocess.run(
        [sys.executable, "-m", "osiris_cli.osiris_repl", "verify-receipt", str(out_path)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=True,
    )
    verify_rec_out = json.loads(proc_verify_rec.stdout)
    assert verify_rec_out["ok"] is True
    assert verify_rec_out["dimensions"]["payload_integrity"] == "INTEGRITY_VERIFIED"
    assert verify_rec_out["dimensions"]["signature_validity"] == "SIGNATURE_VALID"
    assert verify_rec_out["dimensions"]["ledger_inclusion"] == "INCLUSION_UNVERIFIED"

    replay = subprocess.run(
        [sys.executable, "-m", "osiris_cli.osiris_repl", "run", "--capsule", str(cap_path)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    assert replay.returncode == 1
    assert json.loads(replay.stdout)["replayed"] is True


def test_six_dimension_receipt_verification_matrix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify all 6 Stage 7 scenarios: trusted, untrusted, revoked, missing-ledger, tampered, truncated-ledger."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path / ".osiris"))
    pub_pem, priv_pem = execution_capsule.generate_ed25519_keypair_pem(
        hashlib.sha256(b"osiris-rc1-stage7-matrix-seed").digest()
    )
    qasm = 'OPENQASM 3.0;\ninclude "stdgates.inc";\nqubit[2] q;\nbit[2] c;\nh q[0];\ncx q[0], q[1];\nc = measure q;'
    source = "organism RC1_Bell { qreg q[2]; h q[0]; cx q[0], q[1]; }"
    req = {
        "schema_version": "osiris.execution-request.v1",
        "request_id": "req-stage7-matrix-001",
        "template_id": "bell-2q",
        "source": source,
        "source_sha256": execution_capsule.sha256_hex(source),
        "qasm": qasm,
        "qasm_sha256": execution_capsule.sha256_hex(qasm),
        "num_qubits": 2,
        "shots": 1024,
        "seed": 42,
        "hardware": False,
        "requested_capabilities": ["sim:local"],
        "noise": {"depolarizing": 0, "dephasing": 0, "readout": 0},
    }
    preimage = {
        "schema_version": "osiris.execution-capsule.v1",
        "canonicalization": "RFC-8785-JCS",
        "issuer": "quantum-ide-rc1",
        "issued_at": "2026-11-30T12:00:00.000Z",
        "expires_at": "2027-11-30T12:00:00.000Z",
        "nonce": "nonce-stage7-matrix-0001",
        "scope": "local:cli-sim",
        "handoff_reason": "USER_REQUESTED_CLI",
        "request": req,
    }
    preimage_json = execution_capsule.jcs_canonicalize(preimage)
    cap_sha = execution_capsule.sha256_hex(preimage_json)
    sig_hex = execution_capsule.sign_ed25519_pem_message(preimage_json, priv_pem)
    capsule = {
        **preimage,
        "capsule_id": cap_sha,
        "capsule_sha256": cap_sha,
        "signature": {
            "status": "SIGNED",
            "algorithm": "Ed25519",
            "key_id": "osiris-rc1-matrix-key",
            "public_key_pem": pub_pem,
            "signature_hex": sig_hex,
        },
        "cli_command": f"osiris run --capsule {cap_sha}",
    }
    ledger_path = tmp_path / ".osiris" / "capsule_ledger.jsonl"
    ledger = execution_capsule.PersistentCapsuleLedger(ledger_path)
    monkeypatch.setattr(
        execution_capsule, "_utc_now_iso", lambda: "2026-11-30T12:01:00.000Z"
    )
    outcome = execution_capsule.execute_capsule_bundle(
        capsule,
        now_iso="2026-11-30T12:01:00.000Z",
        sign_private_key_pem=priv_pem,
        sign_public_key_pem=pub_pem,
        sign_key_id="osiris-rc1-matrix-key",
        trusted_signers={"osiris-rc1-matrix-key": pub_pem},
        ledger=ledger,
    )
    assert outcome["ok"] is True
    bundle = outcome["receipt_bundle"]
    assert bundle["receipt"]["created_at"] == "2026-11-30T12:01:00.000Z"
    entries = ledger.entries
    checkpoint = {
        "ledger_id": ledger.ledger_id,
        "head_sequence": entries[-1]["sequence"],
        "head_entry_sha256": entries[-1]["entry_sha256"],
        "entry_count": len(entries),
    }

    # 1. Trusted signer + intact ledger
    rep_trusted = execution_capsule.verify_evidence_receipt_bundle(
        bundle,
        trusted_signers={"signers": {"osiris-rc1-matrix-key": {"public_key_pem": pub_pem, "status": "ACTIVE"}}},
        ledger=ledger,
        expected_ledger_checkpoint=checkpoint,
    )
    assert rep_trusted["ok"] is True
    assert rep_trusted["dimensions"] == {
        "payload_integrity": "INTEGRITY_VERIFIED",
        "signature_validity": "SIGNATURE_VALID",
        "signer_trust": "SIGNER_TRUSTED",
        "ledger_inclusion": "INCLUSION_UNVERIFIED",
        "execution_provenance": "SIMULATED",
        "hardware_provenance": "SIMULATION_ONLY",
    }

    # 2. Untrusted signer (embedded key present in receipt, but not in trust store)
    rep_untrusted = execution_capsule.verify_evidence_receipt_bundle(
        bundle,
        trusted_signers={"signers": {}},
        ledger=ledger,
        expected_ledger_checkpoint=checkpoint,
    )
    assert rep_untrusted["ok"] is True
    assert rep_untrusted["dimensions"]["signature_validity"] == "SIGNATURE_VALID"
    assert rep_untrusted["dimensions"]["signer_trust"] == "SIGNER_UNTRUSTED"
    assert rep_untrusted["dimensions"]["ledger_inclusion"] == "INCLUSION_UNVERIFIED"

    # 3. Revoked signer
    rep_revoked = execution_capsule.verify_evidence_receipt_bundle(
        bundle,
        trusted_signers={"signers": {"osiris-rc1-matrix-key": {"public_key_pem": pub_pem, "status": "REVOKED"}}},
        ledger=ledger,
        expected_ledger_checkpoint=checkpoint,
    )
    assert rep_revoked["ok"] is True
    assert rep_revoked["dimensions"]["signature_validity"] == "SIGNATURE_VALID"
    assert rep_revoked["dimensions"]["signer_trust"] == "SIGNER_UNTRUSTED"
    assert rep_revoked["dimensions"]["ledger_inclusion"] == "INCLUSION_UNVERIFIED"

    # 4. Missing ledger
    missing_ledger = execution_capsule.PersistentCapsuleLedger(tmp_path / "nonexistent_ledger.jsonl")
    rep_missing = execution_capsule.verify_evidence_receipt_bundle(
        bundle,
        trusted_signers={"osiris-rc1-matrix-key": pub_pem},
        ledger=missing_ledger,
    )
    assert rep_missing["ok"] is True
    assert rep_missing["dimensions"]["signer_trust"] == "SIGNER_TRUSTED"
    assert rep_missing["dimensions"]["ledger_inclusion"] == "NOT_IN_LEDGER"

    # 5. Tampered receipt payload
    tampered_bundle = json.loads(json.dumps(bundle))
    tampered_bundle["receipt"]["output_digest"]["counts"]["00"] += 1
    tampered_bundle["receipt"]["output_digest"]["counts"]["11"] -= 1
    rep_tampered = execution_capsule.verify_evidence_receipt_bundle(
        tampered_bundle,
        trusted_signers={"osiris-rc1-matrix-key": pub_pem},
        ledger=ledger,
    )
    assert rep_tampered["ok"] is False
    assert rep_tampered["dimensions"]["payload_integrity"] == "DIGEST_MISMATCH"

    # 6. Truncated ledger (tail entry removed relative to checkpoint / missing RECEIPT_INCLUDED)
    trunc_path = tmp_path / "truncated_ledger.jsonl"
    trunc_path.write_text("\n".join(json.dumps(e) for e in entries[:-1]) + "\n", encoding="utf-8")
    trunc_ledger = execution_capsule.PersistentCapsuleLedger(trunc_path)
    rep_truncated = execution_capsule.verify_evidence_receipt_bundle(
        bundle,
        trusted_signers={"osiris-rc1-matrix-key": pub_pem},
        ledger=trunc_ledger,
        expected_ledger_checkpoint=checkpoint,
    )
    assert rep_truncated["ok"] is False
    assert rep_truncated["dimensions"]["ledger_inclusion"] == "INCLUSION_MISMATCH"


def test_run_cli_created_at_flag_is_recorded_and_validated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`run --created-at` pins the receipt timestamp explicitly (for cross-implementation replay)
    and rejects malformed values before anything executes; without it the clock is used."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path / ".osiris"))
    pub_pem, priv_pem = execution_capsule.generate_ed25519_keypair_pem(
        hashlib.sha256(b"osiris-created-at-flag-seed").digest()
    )
    qasm = 'OPENQASM 3.0;\ninclude "stdgates.inc";\nqubit[2] q;\nbit[2] c;\nh q[0];\ncx q[0], q[1];\nc = measure q;'
    source = "organism CreatedAt_Bell { qreg q[2]; h q[0]; cx q[0], q[1]; }"
    req = {
        "schema_version": "osiris.execution-request.v1",
        "request_id": "req-created-at-001",
        "template_id": "bell-2q",
        "source": source,
        "source_sha256": execution_capsule.sha256_hex(source),
        "qasm": qasm,
        "qasm_sha256": execution_capsule.sha256_hex(qasm),
        "num_qubits": 2,
        "shots": 1024,
        "seed": 42,
        "hardware": False,
        "requested_capabilities": ["sim:local"],
        "noise": {"depolarizing": 0, "dephasing": 0, "readout": 0},
    }
    preimage = {
        "schema_version": "osiris.execution-capsule.v1",
        "canonicalization": "RFC-8785-JCS",
        "issuer": "quantum-ide-rc1",
        "issued_at": "2026-11-01T00:00:00.000Z",
        "expires_at": "2027-11-01T00:00:00.000Z",
        "nonce": "created-at-nonce-0001",
        "scope": "local:cli-sim",
        "handoff_reason": "USER_REQUESTED_CLI",
        "request": req,
    }
    preimage_json = execution_capsule.jcs_canonicalize(preimage)
    cap_sha = execution_capsule.sha256_hex(preimage_json)
    cap = {
        **preimage,
        "capsule_id": cap_sha,
        "capsule_sha256": cap_sha,
        "signature": {
            "status": "SIGNED",
            "algorithm": "Ed25519",
            "key_id": "osiris-created-at-key",
            "public_key_pem": pub_pem,
            "signature_hex": execution_capsule.sign_ed25519_pem_message(preimage_json, priv_pem),
        },
    }
    cap_path = tmp_path / "capsule.json"
    out_path = tmp_path / "bundle.json"
    key_path = tmp_path / "signer.pem"
    pub_path = tmp_path / "signer.pub.pem"
    cap_path.write_text(json.dumps(cap, indent=2), encoding="utf-8")
    key_path.write_text(priv_pem, encoding="utf-8")
    pub_path.write_text(pub_pem, encoding="utf-8")

    with pytest.raises(SystemExit) as bad:
        execution_capsule.dispatch_capsule_cli(
            ["run", "--capsule", str(cap_path), "--created-at", "2026-11-30 00:00:00"]
        )
    assert bad.value.code == 2
    assert not out_path.exists()

    rc = execution_capsule.dispatch_capsule_cli(
        [
            "run",
            "--capsule",
            str(cap_path),
            "--out",
            str(out_path),
            "--sign-key",
            str(key_path),
            "--pub-key",
            str(pub_path),
            "--key-id",
            "osiris-created-at-key",
            "--created-at",
            "2026-11-30T00:00:00.000Z",
        ]
    )
    capsys.readouterr()
    assert rc == 0
    receipt = json.loads(out_path.read_text(encoding="utf-8"))["receipt"]
    assert receipt["created_at"] == "2026-11-30T00:00:00.000Z"
    # No compiler evidence was supplied, so none is recorded (no invented lowering pass).
    assert receipt["compiler_passes"] == []
