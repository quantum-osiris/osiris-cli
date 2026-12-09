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
INPUT_FILES = ("generate_v1_1_0_candidate.py", "reproduce_from_record.py", "requirements-reproduction.txt",
               "REPRODUCTION_ENVIRONMENT.json", "REPRODUCTION_RECEIPT.json", "README.md", ".gitattributes")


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


@pytest.fixture(scope="module")
def repro():
    return _load("_t_v110_reproduce", CAND / "reproduce_from_record.py")


def _flat_record(dst: Path) -> Path:
    """What a download of the planned v1.1.0 record would contain: flat names, nothing else."""
    import shutil

    dst.mkdir()
    plan = json.loads((CAND / "CANDIDATE_MANIFEST.json").read_text(encoding="utf-8"))["upload_plan"]
    for e in plan:
        shutil.copyfile(REPO / e["repository_path"], dst / e["upload_name"])
    for name in ("CANDIDATE_MANIFEST.json", "SHA256SUMS.txt"):
        shutil.copyfile(CAND / name, dst / name)
    return dst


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
                       if p.is_file() and p.name not in INPUT_FILES and "__pycache__" not in p.parts)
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
    # E1 reaches the abstract, the discussion and the conclusion, not only the design section
    assert "earliest independent timestamp falls after the second" in abstract
    assert "Not independently timestamped for W1 and W2." in flat
    conclusion = flat.split("\\section{Conclusion}", 1)[1].split("\\section", 1)[0]
    assert "Six preregistered windows" not in flat and "earliest independent timestamp falls after" in conclusion
    # E2: the ages are computed from the window rows and stated in the methods
    nums = json.loads((CAND / "echo_confirm_numbers.public.json").read_text(encoding="utf-8"))
    ages = gen.calibration_ages_hours(nums["windows"])
    assert f"properties timestamp was {min(ages):.2f}-{max(ages):.2f} h old (Table 1)" in flat
    # E4: no stub, and the reproduction route is named
    assert "stub" not in flat and "reproduce\\_from\\_record.py" in flat
    assert "requirements-reproduction.txt" in flat
    zen = json.loads((CAND / "zenodo_metadata.json").read_text(encoding="utf-8"))
    assert zen["version"] == "1.1.0"
    assert {"identifier": "10.5281/zenodo.24988612", "relation": "isNewVersionOf", "scheme": "doi"} in \
        zen["related_identifiers"]
    assert "measured hours before" not in zen["description"].split("</p>", 1)[1]
    assert "earliest independent timestamp falls after the second" in zen["description"]


def test_readme_post_hoc_subset_matches_numbers():
    """The README's W3-W6 subset is labelled post hoc and descriptive, and its values come from the numbers."""
    readme = (CAND / "README.md").read_text(encoding="utf-8")
    nums = json.loads((CAND / "echo_confirm_numbers.public.json").read_text(encoding="utf-8"))
    deltas = {w["window"]: w["delta_primary"] for w in nums["windows"]}
    sub = [deltas[f"W{i}"] for i in range(3, 7)]
    assert "Post hoc context for E1 (descriptive; not a test, not in the paper)" in readme
    assert ", ".join(f"{d:.3f}" for d in sub[:-1]) + f" and {sub[-1]:.3f}" in readme
    assert f"mean {sum(sub) / 4:.3f}" in readme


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
    sums_text = (CAND / "SHA256SUMS.txt").read_text(encoding="utf-8")
    sums = {name: sha for sha, name in (line.split("  ", 1) for line in sums_text.split("\n") if line)}
    plan = {e["upload_name"]: e for e in cand["upload_plan"]}
    assert set(sums) == set(plan) | {"CANDIDATE_MANIFEST.json"}
    assert "SHA256SUMS.txt" not in sums and "CANDIDATE_MANIFEST.json" not in plan
    for name, e in plan.items():
        assert sums[name] == e["sha256"] == _sha(REPO / e["repository_path"]), name
    assert sums["CANDIDATE_MANIFEST.json"] == _sha(CAND / "CANDIDATE_MANIFEST.json")
    # the chain has no cycle: the manifest does not carry the checksum file's hash
    assert _sha(CAND / "SHA256SUMS.txt") not in (CAND / "CANDIDATE_MANIFEST.json").read_text(encoding="utf-8")
    card = (CAND / "PUBLICATION_AUTHORIZATION_CARD.md").read_text(encoding="utf-8")
    assert _sha(CAND / "SHA256SUMS.txt") in card and "WAITING_OPERATOR_APPROVAL" in card
    numbers = json.loads((CAND / "echo_confirm_numbers.public.json").read_text(encoding="utf-8"))
    archived = json.loads((V100 / "echo_confirm_numbers.json").read_text(encoding="utf-8"))
    assert numbers == sanitize(archived)[0]
    # v1.0.0's two checksum defects are gone: every upload is listed, and only uploads are listed
    assert "_pdf_preprint_renderer.py" in sums and "publish_echo_confirm_to_zenodo.py" not in sums


def test_derived_staging_script_only_moves_the_credential_import():
    import ast

    v100 = (REPO / "experiments" / "echo_fez_staged" / "stage_and_harvest_echo_fez.py").read_text(encoding="utf-8")
    derived = (CAND / "derived" / "stage_and_harvest_echo_fez.py").read_text(encoding="utf-8")

    def top_imports(src):
        return {(n.module if isinstance(n, ast.ImportFrom) else n.names[0].name) for n in ast.parse(src).body
                if isinstance(n, (ast.Import, ast.ImportFrom))}

    assert "osiris_cli.ibm_credentials" in top_imports(v100)
    assert "osiris_cli.ibm_credentials" not in top_imports(derived)
    strip = [ln for ln in derived.split("\n") if "osiris_cli.ibm_credentials" not in ln and not ln.startswith("# v1.1.0")
             and not ln.startswith("# the analysis can load")]
    orig = [ln for ln in v100.split("\n") if "osiris_cli.ibm_credentials" not in ln]
    assert [ln for ln in strip if ln.strip()] == [ln for ln in orig if ln.strip()]
    plan = json.loads((CAND / "CANDIDATE_MANIFEST.json").read_text(encoding="utf-8"))["upload_plan"]
    entry = next(e for e in plan if e["upload_name"] == "stage_and_harvest_echo_fez.py")
    assert entry["derived_from"]["v1_0_0_sha256"] == hashlib.sha256(v100.encode("utf-8")).hexdigest()
    assert entry["layout_path"] == "experiments/echo_fez_staged/stage_and_harvest_echo_fez.py"


def test_record_reproduces_standalone_without_stubs(repro, tmp_path):
    pytest.importorskip("qiskit")
    record = _flat_record(tmp_path / "record")
    res = repro.reproduce(record, tmp_path / "work", sys.executable, paper=True)
    assert res["verdict"] == "REPRODUCED", res
    assert res["inventory_problems"] == [] and res["files_in_record"] == len(list(record.iterdir()))
    assert res["compute"]["numbers_byte_identical"] and all(res["paper"]["byte_identical"].values())
    assert res["isolation"] == {"stubbed_modules": [], "refused": [],
                                "files_opened_outside_record_and_interpreter": []}
    assert "papers/echo_fez_confirm_six_window/compute_echo_confirm_numbers.py" in res["compute"]["files_opened"]
    assert not any(p.startswith("osiris_cli/") for p in res["compute"]["files_opened"])


def test_record_inventory_rejects_tampering(repro, tmp_path):
    record = _flat_record(tmp_path / "record")
    with open(record / "W3_window_record.public.json", "ab") as f:
        f.write(b" ")
    (record / "unlisted.txt").write_text("x", encoding="utf-8")
    (record / "echo_fez_confirm_six_window.pdf").unlink()
    res = repro.reproduce(record, tmp_path / "work", sys.executable)
    assert res["verdict"] == "NOT_RUN"
    assert res["inventory_problems"] == [
        "unlisted.txt: in the record but not in SHA256SUMS.txt",
        "echo_fez_confirm_six_window.pdf: listed in SHA256SUMS.txt but missing",
        "W3_window_record.public.json: sha256 differs from SHA256SUMS.txt"]
    assert not (tmp_path / "work").exists()


def test_record_layout_must_come_from_the_hashed_manifest(repro, tmp_path):
    record = _flat_record(tmp_path / "record")
    m = json.loads((record / "CANDIDATE_MANIFEST.json").read_text(encoding="utf-8"))
    m["upload_plan"][0]["layout_path"] = "../escape.py"
    (record / "CANDIDATE_MANIFEST.json").write_text(json.dumps(m), encoding="utf-8")
    assert repro.reproduce(record, tmp_path / "w1", sys.executable)["inventory_problems"] == [
        "CANDIDATE_MANIFEST.json: sha256 differs from SHA256SUMS.txt"]
    sums = repro.parse_sums((record / "SHA256SUMS.txt").read_text(encoding="utf-8"))[0]
    sums["CANDIDATE_MANIFEST.json"] = repro.sha256_file(record / "CANDIDATE_MANIFEST.json")
    layout, problems = repro.layout_from_manifest(record, sums)
    assert any("unusable layout_path '../escape.py'" in p for p in problems)


def test_harness_confines_imports_network_and_environment(repro, tmp_path, monkeypatch):
    """The isolation is enforced, not assumed: an installed osiris_cli, a provider client, a socket connection
    and an inherited token variable are all unavailable inside the harness."""
    monkeypatch.setenv("QISKIT_IBM_TOKEN", "not-a-real-token")
    root = tmp_path / "record_root"
    (root / "papers").mkdir(parents=True)
    (root / "papers" / "inside.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "probe.py").write_text(
        "import json, os, socket, sys\n"
        "sys.path.insert(0, os.getcwd())\n"
        "out = {}\n"
        "for mod in ('osiris_cli', 'osiris_cli.ibm_credentials', 'dnalang', 'qiskit_ibm_runtime', 'papers.inside'):\n"
        "    try:\n"
        "        __import__(mod); out[mod] = 'imported'\n"
        "    except ImportError as e:\n"
        "        out[mod] = 'refused' if 'reproduction harness' in str(e) else 'absent'\n"
        "try:\n"
        "    socket.create_connection(('127.0.0.1', 9), timeout=1); out['net'] = 'connected'\n"
        "except PermissionError:\n"
        "    out['net'] = 'refused'\n"
        "except OSError:\n"
        "    out['net'] = 'attempted'\n"
        "out['token'] = os.environ.get('QISKIT_IBM_TOKEN')\n"
        "out['home_entries'] = os.listdir(os.environ['HOME'])\n"
        "open('probe.json', 'w').write(json.dumps(out))\n", encoding="utf-8")
    run = repro.run_guarded(root, "probe.py", [], sys.executable, 120)
    assert run["exit_code"] == 0, run
    out = json.loads((root / "probe.json").read_text(encoding="utf-8"))
    assert out["osiris_cli"] == out["osiris_cli.ibm_credentials"] == out["dnalang"] == "refused"
    assert out["qiskit_ibm_runtime"] == "refused" and out["papers.inside"] == "imported"
    assert out["net"] == "refused" and out["token"] is None and out["home_entries"] == []
    assert "socket.connect" in run["refused"] or "socket.getaddrinfo" in run["refused"]
