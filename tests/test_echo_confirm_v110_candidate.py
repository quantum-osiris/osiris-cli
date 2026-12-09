"""ECHO-FEZ-CONFIRM v1.0.0 archive closure and the local v1.1.0 correction candidate (WP-11; nothing published)."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from osiris_cli.public_export import sanitize, verify_manifest

REPO = Path(__file__).resolve().parents[1]
V100 = REPO / "papers" / "echo_fez_confirm_six_window"
CAND = REPO / "papers" / "echo_fez_confirm_six_window_v1_1_0_candidate"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


@pytest.fixture(scope="module")
def closure():
    return _load("_t_archive_closure", REPO / "experiments" / "echo_fez_confirmatory" / "archive_closure_check.py")


@pytest.fixture(scope="module")
def gen():
    return _load("_t_v110_candidate", CAND / "generate_v1_1_0_candidate.py")


def test_v100_published_files_untouched(closure):
    receipt = json.loads((V100 / "zenodo_receipt.json").read_text(encoding="utf-8"))["files"]
    layout = closure.archive_layout()
    assert set(layout) == set(receipt) and len(layout) == 37
    changed = [name for name, rel in layout.items() if _sha(REPO / rel) != receipt[name]]
    assert changed == []


def test_closure_rejects_substitution_outside_record(closure, tmp_path):
    with pytest.raises(SystemExit):
        closure.check("repo", tmp_path, False, substitutions={"experiments/not_archived.json": tmp_path / "x"})


def test_archive_reproduces_numbers_and_paper_from_record_alone(closure, tmp_path):
    pytest.importorskip("qiskit")
    res = closure.check("repo", tmp_path, True)
    assert res["verdict"] == "REPRODUCED_WITH_STUBBED_CREDENTIAL_IMPORT", res
    assert res["compute"]["numbers_identical_to_archive"] is True
    assert all(res["paper"]["byte_identical"].values())
    assert res["sha256sums_entries_not_uploaded"] == [
        "papers/echo_fez_confirm_six_window/publish_echo_confirm_to_zenodo.py",
        "papers/echo_fez_confirm_six_window/zenodo_metadata.json"]


def test_candidate_regenerates_byte_identically(gen, tmp_path):
    pytest.importorskip("qiskit")
    out = tmp_path / "cand"
    gen.generate(out)
    produced = sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file())
    committed = sorted(p.relative_to(CAND).as_posix() for p in CAND.rglob("*")
                       if p.is_file() and p.name not in ("generate_v1_1_0_candidate.py", "README.md", ".gitattributes")
                       and "__pycache__" not in p.parts)
    assert produced == committed
    assert [n for n in produced if (out / n).read_bytes() != (CAND / n).read_bytes()] == []


def test_candidate_text_carries_e1_to_e4(gen):
    tex = (CAND / "echo_fez_confirm_six_window.tex").read_text(encoding="utf-8")
    flat = " ".join(tex.split())
    abstract = flat.split("\\begin{abstract}", 1)[1].split("\\end{abstract}", 1)[0]
    assert "measured hours before" not in abstract and "measured before a job runs" in abstract
    assert flat.count("measured hours before") == 1  # quoted once, in the correction notice
    assert "is not independently attested" in flat and "pull request \\#95" in flat
    assert "does not establish that the text was registered before they ran" in flat
    assert "(TESSERACT-MAP-02)" in flat and "(TESSERACT-MAP-04)" in flat
    assert "Correction notice" in flat and "PUBLIC\\_EXPORT\\_MANIFEST.json" in flat
    assert "was committed at 2026-11-30 14:48:44 UTC, before W1" not in flat
    zen = json.loads((CAND / "zenodo_metadata.json").read_text(encoding="utf-8"))
    assert zen["version"] == "1.1.0"
    assert {"identifier": "10.5281/zenodo.24988612", "relation": "isNewVersionOf", "scheme": "doi"} in \
        zen["related_identifiers"]


def test_public_records_map_explicitly_to_v100_hashes():
    manifest = json.loads((CAND / "public_records" / "PUBLIC_EXPORT_MANIFEST.json").read_text(encoding="utf-8"))
    assert verify_manifest(manifest, CAND / "public_records") == []
    assert len(manifest["entries"]) == 8
    for e in manifest["entries"]:
        src = REPO / e["source"]
        assert _sha(src) == e["source_sha256"]
        assert [c["path"] for c in e["transformations"]] == ["/credential_provenance/key_file_sha256_prefix16"]
        public = json.loads((CAND / "public_records" / e["output"]).read_text(encoding="utf-8"))
        assert public == sanitize(json.loads(src.read_text(encoding="utf-8")))[0]


def test_candidate_manifest_and_sums_agree():
    cand = json.loads((CAND / "CANDIDATE_MANIFEST.json").read_text(encoding="utf-8"))
    assert cand["status"].startswith("CANDIDATE") and cand["numbers_changed"] is False
    sums = [line.split("  ", 1) for line in (CAND / "SHA256SUMS.txt").read_text(encoding="utf-8").split("\n") if line]
    assert {rel: sha for sha, rel in sums} == {e["repository_path"]: e["sha256"] for e in cand["upload_plan"]}
    for sha, rel in sums:
        assert _sha(REPO / rel) == sha, rel
    numbers = json.loads((CAND / "echo_confirm_numbers.public.json").read_text(encoding="utf-8"))
    archived = json.loads((V100 / "echo_confirm_numbers.json").read_text(encoding="utf-8"))
    assert numbers == sanitize(archived)[0]
