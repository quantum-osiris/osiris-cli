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


def test_subprocess_execution_and_capsule_roundtrip_outside_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify subprocess execution and CLI capsule/receipt roundtrip from an isolated working directory."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path / ".osiris"))
    pythonpath = os.pathsep.join(
        path for path in (str(REPO_ROOT), os.environ.get("PYTHONPATH", "")) if path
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
