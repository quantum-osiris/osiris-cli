"""Verification-aware Cartographer: manifest, renderers, export, CLI and REPL wiring.

Unit tests inject fakes for the three track modules (evidence_resolver, seam_contracts,
substrate_topology) through sys.modules, so they pin only the renderer's own contract.
One integration test uses the real track modules and skips if any is absent.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import sys
import types
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

rfc8785 = pytest.importorskip("rfc8785")

from osiris_cli import architecture  # noqa: E402
from osiris_cli.architecture import _shared, renderer  # noqa: E402

DNA = "dna::}{::lang"
COMMIT = "c" * 40
CONTROL = ("Deterministic Artifact Binding: RFC 8785 canonical JSON (JCS) serialized to UTF-8 bytes "
           "and hashed with SHA-256")
TRACK_NAMES = ("evidence_resolver", "seam_contracts", "substrate_topology")


# ── fakes for the three track modules ────────────────────────────────────────

def _fake_evidence_resolver(calls):
    m = types.ModuleType("osiris_cli.architecture.evidence_resolver")
    m.CONTROL_WORDING = CONTROL
    m.STATUS_LEGEND = {"V": "verified", "I": "implemented", "P": "proposed", "B": "blocked", "U": "unknown"}

    def trust_boundaries(repo_root):
        return [{"id": "TB.L4_L7", "from_zone": "L4 Unpromoted Proposal", "to_zone": "L7 Promotion Gate",
                 "guard": "living.Osiris.gate"}]

    def claims_register_count():
        return 7

    def layer_nodes(repo_root):
        return [
            _shared.node_spec("L3.claims_register", "L3", "claims register", "osiris_cli/claims.py", "REGISTER",
                              "tests/test_claims_gate.py"),
            _shared.node_spec("L5.payload_gate", "L5", "stub gate <script>&\"'", "payload_gate.py",
                              "check_payload", "tests/test_payload_gate.py"),
            _shared.node_spec("L4.synthesize", "L4", "draft proposer", "osiris_termux_console.py", "_synthesize", ""),
        ]

    def git_commit_sha(repo_root, runner=None):
        calls.append("git")
        return runner() if runner is not None else COMMIT

    def load_receipts(path):
        return json.loads(Path(path).read_text(encoding="utf-8"))

    def resolve_all(specs, repo_root, commit_sha=None, receipts=None, git_runner=None):
        out = []
        for s in specs:
            rec = (receipts or {}).get(s["test_path"]) if s["test_path"] else None
            if rec is not None and rec.get("exit_code") == 0:
                status, reasons = "V", ["receipt passed at " + str(commit_sha)]
            elif s["test_path"]:
                status, reasons = "I", ["test exists, no passing receipt </script><!--"]
            else:
                status, reasons = "U", ["no test"]
            evidence = {"commit_sha": commit_sha, "source_path": s["source_path"], "symbol": s["symbol"]}
            out.append(dict(s, status=status, status_reasons=reasons, evidence=evidence,
                            evidence_sha256=_shared.sha256_canonical(evidence)))
        return out

    def status_counts(resolved):
        counts = {k: 0 for k in _shared.STATUS_CODES}
        for n in resolved:
            counts[n["status"]] += 1
        return counts

    def run_test_receipts(test_paths, repo_root, python=sys.executable, runner=None, timeout=300.0,
                          commit_sha=None):
        calls.append(("run_test_receipts", tuple(test_paths), python, commit_sha))
        return {t: {"test_path": t, "collected": 3, "passed": 3, "failed": 0, "exit_code": 0,
                    "commit_sha": commit_sha} for t in test_paths}

    def write_receipts(receipts, path):
        calls.append(("write_receipts", str(path)))
        Path(path).write_text(json.dumps(receipts, sort_keys=True) + "\n", encoding="utf-8")

    for fn in (trust_boundaries, claims_register_count, layer_nodes, git_commit_sha, load_receipts, resolve_all,
               status_counts, run_test_receipts, write_receipts):
        setattr(m, fn.__name__, fn)
    return m


def _fake_seam_contracts():
    m = types.ModuleType("osiris_cli.architecture.seam_contracts")
    m.SEAM_FIELDS = ("caller", "callee", "inputs", "outputs", "invariants", "failure_mode", "test")

    def seam_nodes():
        contract = {f: f"{f} value" for f in m.SEAM_FIELDS}
        return [_shared.node_spec("seam.exec_kernel.run", "SEAM", "exec kernel seam",
                                  "osiris_cli/orchestration/agents.py", "VerificationAgent", "",
                                  kind="call", contract=contract,
                                  contract_sha256=_shared.sha256_canonical(contract))]

    def audit_seams(repo_root):
        return [f"seam.exec_kernel.run: no test for {DNA}"]

    m.seam_nodes = seam_nodes
    m.audit_seams = audit_seams
    return m


def _fake_substrate_topology():
    m = types.ModuleType("osiris_cli.architecture.substrate_topology")

    def topology_nodes(repo_root):
        return [_shared.node_spec("substrate.beta.ram", "SUBSTRATE", "Node Beta RAM", "", "", ""),
                _shared.node_spec("sync.quarantine", "SYNC", "quarantine staging", "osiris_cli/probes.py",
                                  "resolve_sibling_repo", "tests/test_preflight_and_paths.py")]

    def substrate_snapshot(repo_root, probe=True, runner=None):
        return {"probed": bool(probe), "nodes": ["alpha", "beta"], "horizon_s": [300.0, 1800.0]}

    m.topology_nodes = topology_nodes
    m.substrate_snapshot = substrate_snapshot
    return m


@pytest.fixture
def fakes(monkeypatch, tmp_path):
    calls = []
    mods = {
        "evidence_resolver": _fake_evidence_resolver(calls),
        "seam_contracts": _fake_seam_contracts(),
        "substrate_topology": _fake_substrate_topology(),
    }
    for name, mod in mods.items():
        monkeypatch.setitem(sys.modules, f"osiris_cli.architecture.{name}", mod)
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(renderer, "default_repo_root", lambda: repo)
    return types.SimpleNamespace(calls=calls, repo=repo, mods=mods)


def _build(fakes, **kw):
    kw.setdefault("repo_root", fakes.repo)
    kw.setdefault("probe", False)
    kw.setdefault("git_runner", lambda: COMMIT)
    return renderer.build_architecture_manifest(**kw)


def _payload(manifest):
    return {k: v for k, v in manifest.items() if k != "manifest_sha256"}


# ── backward compatibility ───────────────────────────────────────────────────

def test_package_keeps_the_flat_module_api():
    for name in ("PRINCIPLE", "Layer", "LAYERS", "SUBSYSTEMS", "live_state", "compact", "full", "ledger_detail"):
        assert hasattr(architecture, name), name
    assert callable(architecture.build_architecture_manifest)
    assert callable(architecture.export_architecture)
    assert architecture.Layer is architecture._core.Layer
    assert architecture.LAYERS is architecture._core.LAYERS


def test_package_wrappers_delegate_to_renderer(fakes, tmp_path):
    m = architecture.build_architecture_manifest(repo_root=fakes.repo, probe=False, git_runner=lambda: COMMIT)
    assert renderer.verify_manifest(m)
    p = architecture.export_architecture("json", out=tmp_path / "w.json", manifest=m)
    assert json.loads(p.read_text(encoding="utf-8")) == m


# ── manifest ─────────────────────────────────────────────────────────────────

def test_manifest_schema_and_digest_recompute_with_rfc8785(fakes):
    m = _build(fakes)
    assert m["schema"] == renderer.MANIFEST_SCHEMA == "osiris.architecture_manifest.v1"
    assert m["control_wording"] == CONTROL
    assert m["principle"] == architecture.PRINCIPLE
    assert m["commit_sha"] == COMMIT
    assert m["claims_registered"] == 7
    assert [ly["key"] for ly in m["layers"]] == [f"L{i}" for i in range(9)]
    assert [n["node_id"] for n in m["nodes"]] == sorted(n["node_id"] for n in m["nodes"])
    assert m["node_count"] == 6
    assert sum(m["status_counts"].values()) == 6
    assert any(tb["id"] == "TB.L4_L7" for tb in m["trust_boundaries"])
    assert m["substrate"]["probed"] is False
    assert not any(re.search(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", json.dumps(v)) for v in _payload(m).values())
    assert m["manifest_sha256"] == hashlib.sha256(rfc8785.dumps(_payload(m))).hexdigest()
    assert renderer.verify_manifest(m)
    # JSON round trip keeps the digest valid
    assert renderer.verify_manifest(json.loads(renderer.render_json(m)))


def test_manifest_is_deterministic(fakes):
    a, b = _build(fakes), _build(fakes)
    assert a == b
    assert renderer.render_json(a) == renderer.render_json(b)
    assert renderer.render_svg(a) == renderer.render_svg(b)
    assert renderer.render_html(a) == renderer.render_html(b)


def test_tampered_manifest_fails_verification(fakes):
    m = _build(fakes)
    t = json.loads(json.dumps(m))
    t["nodes"][0]["status"] = "V" if t["nodes"][0]["status"] != "V" else "B"
    assert not renderer.verify_manifest(t)
    t2 = dict(m, manifest_sha256="0" * 64)
    assert not renderer.verify_manifest(t2)
    assert not renderer.verify_manifest({k: v for k, v in m.items() if k != "manifest_sha256"})
    assert not renderer.verify_manifest(dict(m, schema="other"))


def test_receipts_drive_status_and_summary(fakes, tmp_path):
    rec_path = tmp_path / "receipts.json"
    rec_path.write_text(json.dumps({"tests/test_claims_gate.py": {
        "collected": 4, "passed": 4, "failed": 0, "exit_code": 0}}), encoding="utf-8")
    m = _build(fakes, receipts=rec_path)
    node = next(n for n in m["nodes"] if n["node_id"] == "L3.claims_register")
    assert node["status"] == "V"
    summ = m["receipts"]["tests/test_claims_gate.py"]
    assert summ["passed"] == 4 and summ["exit_code"] == 0 and _shared.is_hex64(summ["receipt_sha256"])
    with pytest.raises(FileNotFoundError):
        _build(fakes, receipts=tmp_path / "absent.json")


def test_default_receipts_file_is_loaded_when_present(fakes):
    p = fakes.repo / renderer.DEFAULT_RECEIPTS
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps({"tests/test_payload_gate.py": {"collected": 1, "passed": 1, "failed": 0,
                                                             "exit_code": 0}}), encoding="utf-8")
    m = _build(fakes)
    assert "tests/test_payload_gate.py" in m["receipts"]
    assert next(n for n in m["nodes"] if n["node_id"] == "L5.payload_gate")["status"] == "V"


# ── renderers ────────────────────────────────────────────────────────────────

def test_dna_literal_preserved_in_every_format(fakes):
    m = _build(fakes)
    assert DNA in json.dumps(m["subsystems"], ensure_ascii=False)
    assert DNA in renderer.render_json(m)
    assert DNA in renderer.render_svg(m)
    assert DNA in renderer.render_html(m)


def test_svg_palette_parses_and_marks_status(fakes):
    m = _build(fakes)
    svg = renderer.render_svg(m)
    for colour in (renderer.WHITE, renderer.SLATE, renderer.EMERALD):
        assert colour in svg
    root = ET.fromstring(svg.encode("utf-8"))
    assert root.tag.endswith("svg")
    assert m["manifest_sha256"] in svg
    desc = root.find("{http://www.w3.org/2000/svg}desc")
    assert desc is not None and m["manifest_sha256"] in desc.text
    for lane in renderer.LANES:
        assert f'data-lane="{lane}"' in svg
    for n in m["nodes"]:
        assert f"[{n['status']}] {n['node_id']}" in svg
    assert 'class="trust-boundary" id="TB.L4_L7"' in svg
    assert "<script>" not in svg and "&lt;script&gt;" in svg


def test_svg_verified_node_is_emerald(fakes, tmp_path):
    rec = {"tests/test_claims_gate.py": {"collected": 1, "passed": 1, "failed": 0, "exit_code": 0}}
    svg = renderer.render_svg(_build(fakes, receipts=rec))
    block = svg.split('data-node-id="L3.claims_register"', 1)[1].split("</g>", 1)[0]
    assert f'fill="{renderer.EMERALD}"' in block


def test_html_is_self_contained_with_bezier_connectors_and_embedded_json(fakes):
    m = _build(fakes)
    html = renderer.render_html(m)
    assert html.count("<details") >= len(renderer.LANES)
    assert "<summary>" in html
    assert renderer.BLUE in html and renderer.TEAL in html
    assert re.search(r'<path[^>]*d="M [\d.]+ [\d.]+ C [\d.\- ]+"', html)
    assert "http://" not in html and "https://" not in html
    assert not re.search(r'(src|href)\s*=|@import|url\(', html)
    match = re.search(r'<script type="application/json" id="osiris-manifest">(.*?)</script>', html, re.S)
    assert match is not None
    body = match.group(1)
    assert "<" not in body
    assert json.loads(body) == m
    assert html.count("</script>") == 1
    assert "\r" not in html


# ── export ───────────────────────────────────────────────────────────────────

def test_export_writes_lf_only_utf8_files(fakes, tmp_path):
    m = _build(fakes)
    for fmt in renderer.FORMATS:
        p = renderer.export_architecture(fmt, out=tmp_path / "out" / f"m.{fmt}", manifest=m)
        data = p.read_bytes()
        assert b"\r" not in data and data.endswith(b"\n")
        assert DNA.encode("utf-8") in data
    default = renderer.export_architecture("svg", repo_root=fakes.repo, probe=False)
    assert default == fakes.repo / "artifacts" / "architecture_manifest.svg"
    assert default.is_file()
    with pytest.raises(ValueError):
        renderer.export_architecture("pdf", out=tmp_path / "m.pdf", manifest=m)


@pytest.mark.parametrize("name", [".env", ".env.local", "prod.env", "apikey.json", "aws_credentials.json",
                                  "client_secret.html", "token.svg", "id_rsa", "server.pem", "my.key", ".netrc"])
def test_export_refuses_secret_pattern_filenames(fakes, tmp_path, name):
    m = _build(fakes)
    with pytest.raises(ValueError):
        renderer.export_architecture("json", out=tmp_path / name, manifest=m)
    assert not (tmp_path / name).exists()


# ── CLI ──────────────────────────────────────────────────────────────────────

def test_cli_usage_errors_return_2(fakes, tmp_path):
    buf = io.StringIO()
    assert renderer.architecture_cli(["--export", "pdf"], out_stream=buf) == 2
    assert "unknown format" in buf.getvalue()
    assert renderer.architecture_cli(["--export", "json,svg", "--out", str(tmp_path / "x")],
                                     out_stream=io.StringIO()) == 2
    assert renderer.architecture_cli(["--bogus"], out_stream=io.StringIO()) == 2
    assert renderer.architecture_cli(["--export", "json", "--out", str(tmp_path / ".env")],
                                     out_stream=io.StringIO()) == 2
    assert renderer.architecture_cli(["--help"], out_stream=io.StringIO()) == 0


def test_cli_status_table_and_exports(fakes, tmp_path):
    buf = io.StringIO()
    assert renderer.architecture_cli(["--no-probe"], out_stream=buf) == 0
    text = buf.getvalue()
    assert "L3.claims_register" in text and "[I]" in text and "manifest_sha256 " in text
    assert max(len(line) for line in text.splitlines()) < 120

    buf = io.StringIO()
    assert renderer.architecture_cli(["--no-probe", "--export", "json,svg", "--export", "html"], out_stream=buf) == 0
    for ext in ("json", "svg", "html"):
        assert (fakes.repo / "artifacts" / f"architecture_manifest.{ext}").is_file()
    written = json.loads((fakes.repo / "artifacts" / "architecture_manifest.json").read_text(encoding="utf-8"))
    assert renderer.verify_manifest(written)
    assert written["manifest_sha256"] in buf.getvalue()


def test_cli_run_tests_records_receipts_with_current_interpreter(fakes, tmp_path):
    for t in ("tests/test_claims_gate.py", "tests/test_payload_gate.py"):
        (fakes.repo / t).parent.mkdir(parents=True, exist_ok=True)
        (fakes.repo / t).write_text("def test_x():\n    assert 1 + 1 == 2\n", encoding="utf-8")
    out = tmp_path / "m.json"
    buf = io.StringIO()
    assert renderer.architecture_cli(["--run-tests", "--no-probe", "--export", "json", "--out", str(out)],
                                     out_stream=buf) == 0
    run = next(c for c in fakes.calls if isinstance(c, tuple) and c[0] == "run_test_receipts")
    assert run[1] == ("tests/test_claims_gate.py", "tests/test_payload_gate.py")
    assert run[2] == sys.executable and run[3] == COMMIT
    assert "tests/test_preflight_and_paths.py" in buf.getvalue()  # missing file reported, not run
    assert (fakes.repo / renderer.DEFAULT_RECEIPTS).is_file()
    m = json.loads(out.read_text(encoding="utf-8"))
    assert m["status_counts"]["V"] == 2 and renderer.verify_manifest(m)


# ── REPL and console-script wiring ───────────────────────────────────────────

@pytest.fixture
def osiris_repl():
    return pytest.importorskip("osiris_cli.osiris_repl")


def test_repl_export_writes_and_run_tests_is_refused(fakes, tmp_path, capsys, osiris_repl):
    out = tmp_path / "repl.json"
    osiris_repl.execute_architecture(f"--export json --out {out} --no-probe")
    assert renderer.verify_manifest(json.loads(out.read_text(encoding="utf-8")))

    osiris_repl.execute_architecture(f"--run-tests --export json --out {tmp_path / 'no.json'}")
    assert "not available in the REPL" in capsys.readouterr().out
    assert not (tmp_path / "no.json").exists()
    assert not any(isinstance(c, tuple) and c[0] == "run_test_receipts" for c in fakes.calls)
    # even if the guard were bypassed, the REPL parser does not know the flag
    assert renderer.architecture_cli(["--run-tests"], out_stream=io.StringIO(), allow_run_tests=False) == 2


def test_repl_dispatch_passes_arguments(fakes, tmp_path, osiris_repl):
    out = tmp_path / "dispatch.svg"
    osiris_repl.dispatch_command(osiris_repl.SESSION, f"/arch --export svg --out {out} --no-probe")
    ET.fromstring(out.read_bytes())


def test_console_script_main_dispatches_architecture(fakes, tmp_path, osiris_repl, monkeypatch):
    monkeypatch.setattr(osiris_repl, "boot_repl", lambda: pytest.fail("REPL must not start"))
    out = tmp_path / "main.json"
    with pytest.raises(SystemExit) as exc:
        osiris_repl.main(["architecture", "--export", "json", "--out", str(out), "--no-probe"])
    assert exc.value.code == 0
    assert renderer.verify_manifest(json.loads(out.read_text(encoding="utf-8")))
    with pytest.raises(SystemExit) as exc:
        osiris_repl.main(["architecture", "--export", "nope"])
    assert exc.value.code == 2


# ── integration with the real track modules ──────────────────────────────────

def test_integration_with_real_track_modules(tmp_path):
    for name in TRACK_NAMES:
        pytest.importorskip(f"osiris_cli.architecture.{name}")
    repo = renderer.default_repo_root()
    m = renderer.build_architecture_manifest(repo_root=repo, receipts={}, commit_sha=COMMIT, probe=False)
    assert renderer.verify_manifest(m)
    assert m["manifest_sha256"] == hashlib.sha256(rfc8785.dumps(_payload(m))).hexdigest()
    assert m["control_wording"] == CONTROL
    assert any(tb.get("id") == "TB.L4_L7" for tb in m["trust_boundaries"])
    assert any("contract" in n and "contract_sha256" in n for n in m["nodes"])
    assert {"SUBSTRATE", "SYNC"}.issubset({n["layer"] for n in m["nodes"]})
    assert all(n["status"] in _shared.STATUS_CODES for n in m["nodes"])
    assert sum(m["status_counts"].values()) == len(m["nodes"])
    m2 = renderer.build_architecture_manifest(repo_root=repo, receipts={}, commit_sha=COMMIT, probe=False)
    assert m2["manifest_sha256"] == m["manifest_sha256"]
    for fmt in renderer.FORMATS:
        p = renderer.export_architecture(fmt, out=tmp_path / f"real.{fmt}", manifest=m)
        data = p.read_text(encoding="utf-8")
        assert DNA in data and "\r" not in data
    ET.fromstring((tmp_path / "real.svg").read_bytes())
    html = (tmp_path / "real.html").read_text(encoding="utf-8")
    assert not re.search(r'(src|href)\s*=\s*"https?://', html)
