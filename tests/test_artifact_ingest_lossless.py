"""Lossless multi-line paste coalescing & file-backed artifact ingestion tests (Item 10)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from osiris_cli import artifact_ingest, living, osiris_repl
from tests.test_living import FakeCore, ScriptedMentor, make


def test_unmarked_burst_and_bracketed_paste_preserve_blank_lines_tabs_indentation_and_trailing_spaces(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path))
    o, out = make(tmp_path, core=FakeCore(), mentor=ScriptedMentor())

    # Unified diff / QASM snippet with leading indentation, internal blank lines, tabs, and trailing space (" ")
    diff_lines = [
        "  @@ -1,5 +1,5 @@",
        "   OPENQASM 3.0;",
        " ",
        "\tqubit[2] q;  ",
        "",
        "  -h q[0];",
        "  +ry(1.5707963) q[0];   ",
    ]
    raw_crlf_burst = "\r\n".join(diff_lines) + "\r\n"

    o._hold(living.keys_typed(raw_crlf_burst))
    assert len(o.held) == 1
    held_msg = o.held[0]
    assert held_msg.transport == "unknown"
    assert held_msg.pasted is False
    # Exact internal blank lines, leading indentation, tabs, and trailing spaces are preserved
    assert str(held_msg) == "\n".join(diff_lines)
    assert held_msg.artifact_sha256 == hashlib.sha256(raw_crlf_burst.encode("utf-8")).hexdigest()
    assert held_msg.artifact_path is not None
    assert Path(held_msg.artifact_path).read_bytes() == raw_crlf_burst.encode("utf-8")

    # Verify dispatch_held forwards the exact unstripped string to handle_livlm_prompt
    captured = []
    monkeypatch.setattr(osiris_repl, "handle_livlm_prompt", lambda _st, msg: captured.append(msg))
    osiris_repl.dispatch_held(None, held_msg)
    assert len(captured) == 1
    assert str(captured[0]) == "\n".join(diff_lines)
    assert captured[0].artifact_sha256 == held_msg.artifact_sha256


def test_file_backed_artifact_ingest_preserves_exact_bytes_verifies_manifest_and_blocks_secrets(
    tmp_path: Path, monkeypatch
) -> None:
    osiris_home = tmp_path / "osiris_home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("OSIRIS_HOME", str(osiris_home))

    # Byte-exact CRLF + UTF-8 + blank-line + trailing-whitespace scientific fixture
    raw_payload = (
        b"OPENQASM 3.0;\r\n"
        b"\r\n"
        b"// \xce\xa8 Bell state with trailing spaces   \r\n"
        b"\tqubit[2] q;\r\n"
        b"    h q[0];  \r\n"
    )
    qasm_file = workspace / "bell_exact.qasm"
    qasm_file.write_bytes(raw_payload)

    art = artifact_ingest.ingest_file_artifact(qasm_file, workspace_root=workspace, osiris_home=osiris_home)
    assert art.sha256 == hashlib.sha256(raw_payload).hexdigest()
    assert art.byte_length == len(raw_payload)
    assert art.line_count == 5
    assert art.has_crlf is True
    assert art.has_trailing_newline is True
    assert art.learnable is False
    assert Path(art.blob_path).read_bytes() == raw_payload

    ok, code, manifest = artifact_ingest.verify_ingested_artifact(art.sha256, osiris_home=osiris_home)
    assert ok is True and code == "OK" and manifest is not None
    assert manifest["learnable"] is False

    # Tampering 1 byte in stored .bin fails closed with ARTIFACT_DIGEST_MISMATCH
    Path(art.blob_path).write_bytes(raw_payload[:-1] + b" ")
    ok_bad, code_bad, _ = artifact_ingest.verify_ingested_artifact(art.sha256, osiris_home=osiris_home)
    assert ok_bad is False and code_bad == "ARTIFACT_DIGEST_MISMATCH"

    # Secret filenames are refused BEFORE reading
    for forbidden_name in (".env", ".env.local", "apikey.json", "ibm_apikey_prod.json", "id_ed25519", "tls.pem", "my_secret.txt"):
        sec = workspace / forbidden_name
        sec.write_text("DO_NOT_READ", encoding="utf-8")
        with pytest.raises(artifact_ingest.ArtifactIngestDeniedError):
            artifact_ingest.ingest_file_artifact(sec, workspace_root=workspace, osiris_home=osiris_home)

    # .env.example template is explicitly permitted
    env_example = workspace / ".env.example"
    env_example.write_text("OLLAMA_HOST=http://127.0.0.1:11434\n", encoding="utf-8")
    ex_art = artifact_ingest.ingest_file_artifact(env_example, workspace_root=workspace, osiris_home=osiris_home)
    assert ex_art.byte_length == len("OLLAMA_HOST=http://127.0.0.1:11434\n")

    # Outside-workspace path traversal is refused when workspace_root is set
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    with pytest.raises(artifact_ingest.ArtifactIngestDeniedError):
        artifact_ingest.ingest_file_artifact(outside, workspace_root=workspace, osiris_home=osiris_home)


def test_repl_ingest_command_records_governed_unlearned_exchange_and_verifies(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    osiris_home = tmp_path / "state"
    monkeypatch.setenv("OSIRIS_HOME", str(osiris_home))
    core = FakeCore()
    o, _ = make(osiris_home / "living", core=core, mentor=ScriptedMentor())
    monkeypatch.setattr(osiris_repl, "get_living", lambda: o)

    dna_src = "organism Bell {\n\n  gene entangle() on q0, q1 {\n    helix q0;  \n    bond q0, q1;\n  }\n}\n"
    dna_path = tmp_path / "bell_organism.dna"
    dna_path.write_bytes(dna_src.encode("utf-8"))

    state = osiris_repl.OsirisReplState()
    osiris_repl.dispatch_command(state, f'/ingest "{dna_path}"')
    printed = capsys.readouterr().out
    expected_sha = hashlib.sha256(dna_src.encode("utf-8")).hexdigest()
    assert "Lossless artifact ingested (learnable=False)" in printed
    assert expected_sha in printed
    assert core.learned == []

    rows = [json.loads(ln) for ln in Path(o.log_path).read_text(encoding="utf-8").splitlines() if ln]
    assert rows[-1]["input_transport"] == "file_ingest"
    assert rows[-1]["learnable"] is False
    assert rows[-1]["artifact_sha256"] == expected_sha
    assert rows[-1]["user"] == dna_src

    osiris_repl.dispatch_command(state, f"/ingest verify {expected_sha}")
    verify_out = capsys.readouterr().out
    assert "Artifact VERIFIED (OK)" in verify_out


@pytest.mark.parametrize("byte_size", [31_999, 32_000, 32_001, 64_000, 1_048_576])
def test_streaming_ingest_exact_byte_boundaries_and_context_budget_retrieval(
    tmp_path: Path, monkeypatch, byte_size: int
) -> None:
    """WP3: Exact byte-for-byte round trips across 31,999 / 32,000 / 32,001 / 64,000 / 1,048,576 B."""
    osiris_home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("OSIRIS_HOME", str(osiris_home))

    # Deterministic patterned payload crossing 64 KiB streaming chunk boundaries + CRLF
    block = b"OPENQASM 3.0;\r\nh q[0];  \r\ncx q[0], q[1];\r\n\r\n"
    repeats = (byte_size // len(block)) + 1
    payload = (block * repeats)[:byte_size]
    assert len(payload) == byte_size

    fpath = ws / f"fixture_{byte_size}.qasm"
    fpath.write_bytes(payload)

    art = artifact_ingest.ingest_file_artifact(
        fpath,
        workspace_root=ws,
        owner="research_designer",
        artifact_kind="validated_scientific_evidence",
        osiris_home=osiris_home,
    )
    assert art.byte_length == byte_size
    assert art.sha256 == hashlib.sha256(payload).hexdigest()
    assert art.owner == "research_designer"
    assert art.artifact_kind == "validated_scientific_evidence"
    assert art.training_eligible is False
    assert art.learnable is False
    assert Path(art.blob_path).read_bytes() == payload

    retrieved = artifact_ingest.retrieve_attributed_artifact(
        art.sha256, max_context_bytes=32_000, osiris_home=osiris_home
    )
    assert retrieved["byte_length"] == byte_size
    assert retrieved["owner"] == "research_designer"
    assert retrieved["training_eligible"] is False
    if byte_size <= 32_000:
        assert retrieved["truncated_for_context"] is False
        assert retrieved["excerpt_bytes"] == byte_size
    else:
        assert retrieved["truncated_for_context"] is True
        assert retrieved["excerpt_bytes"] == 32_000


def test_scientific_manifest_strict_validation_and_cli_entrypoint(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """WP3: Reject truncated/NaN/incomplete scientific manifests and forbid direct training enrollment."""
    osiris_home = tmp_path / "home"
    monkeypatch.setenv("OSIRIS_HOME", str(osiris_home))

    with pytest.raises(artifact_ingest.ArtifactIngestDeniedError):
        artifact_ingest.ingest_bytes_artifact(
            b"data",
            artifact_kind="eligible_training_sample",
            osiris_home=osiris_home,
        )

    valid_manifest = json.dumps(
        {
            "byte_length": 512,
            "execution_class": "CLASSICAL_SIMULATOR",
            "hardware": False,
            "schema": "osiris.experiment.manifest.v1",
            "sha256": "a" * 64,
        }
    )
    parsed = artifact_ingest.validate_scientific_manifest(valid_manifest)
    assert parsed["execution_class"] == "CLASSICAL_SIMULATOR"

    bad_manifests = [
        "",
        '{"schema": "osiris.v1", "sha256": "' + ("a" * 64),  # truncated JSON
        '{"schema": "osiris.v1", "sha256": "' + ("a" * 64) + '", "byte_length": 10, "execution_class": "CLASSICAL_SIMULATOR", "fidelity": NaN}',
        '{"schema": "osiris.v1", "sha256": "short", "byte_length": 10, "execution_class": "CLASSICAL_SIMULATOR"}',
        '{"schema": "osiris.v1", "sha256": "' + ("a" * 64) + '", "byte_length": 10, "execution_class": "CLASSICAL_SIMULATOR", "hardware": true}',
    ]
    for bad in bad_manifests:
        with pytest.raises(artifact_ingest.ScientificManifestError):
            artifact_ingest.validate_scientific_manifest(bad)

    f = tmp_path / "cli_sample.dna"
    f.write_bytes(b"organism Bell {}\n")
    rc = artifact_ingest.run_ingest_cli([str(f), "--owner", "analyst", "--json"])
    assert rc == 0
    out_json = json.loads(capsys.readouterr().out)
    assert out_json["ok"] is True and out_json["owner"] == "analyst" and out_json["training_eligible"] is False
    rc_v = artifact_ingest.run_ingest_cli(["verify", out_json["sha256"], "--json"])
    assert rc_v == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
