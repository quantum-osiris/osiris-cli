"""Code runs move between devices: $OSIRIS_HOME paths, memory_sync coverage, export/import bundles.

Two "devices" are two independent run stores, enclaves, receipt chains and git clones in
tmp_path. Models are scripted; acceptance commands are real subprocesses.
"""

import json
import os
import subprocess
import sys

import pytest

from osiris_cli import code_runs, memory_sync as ms
from osiris_cli.code_run_bundle import BundleError, _sha, export_bundle, import_bundle, load_bundle
from osiris_cli.code_runs import RunStore
from osiris_cli.code_task import main as task_main, resume, run_task
from osiris_cli.trio_authz import Receipts

BUGGY = "def add(a, b):\n    return a - b\n"
FIXED = "def add(a, b):\n    return a + b\n"
TEST = "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"
ACCEPT = f"{sys.executable} -m pytest -q -p no:cacheprovider test_calc.py"
GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]


class Device:
    def __init__(self, base, repo):
        self.base = base
        self.repo = repo
        self.store = RunStore(str(base / "runs"))
        self.receipts = str(base / "receipts.jsonl")
        from osiris_cli.pqc_enclave import setup_local_keys
        setup_local_keys(str(base / "runs" / "_enclave"), confirm=lambda prompt: True)

    def rows(self):
        p = self.base / "receipts.jsonl"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


@pytest.fixture
def devices(tmp_path, monkeypatch):
    monkeypatch.delenv("OSIRIS_TEXT_TOOL_CALLS", raising=False)
    origin = tmp_path / "pc" / "repo"
    origin.mkdir(parents=True)
    (origin / "calc.py").write_text(BUGGY)
    (origin / "util.py").write_text("X = 1\n")
    (origin / "test_calc.py").write_text(TEST)
    subprocess.run(["git", "init", "-q"], cwd=origin, check=True)
    subprocess.run([*GIT, "add", "."], cwd=origin, check=True)
    subprocess.run([*GIT, "commit", "-qm", "b"], cwd=origin, check=True)
    other = tmp_path / "phone" / "repo"
    subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True)
    return Device(tmp_path / "pc", origin), Device(tmp_path / "phone", other)


def call(name, **args):
    return {"content": "", "tool_calls": [{"function": {"name": name, "arguments": args}}]}


def scripted(*steps, final="done"):
    script = list(steps) + [{"content": final}]
    return lambda messages, tools, model: script.pop(0) if script else {"content": final}


def start(dev, *steps, **kw):
    kw.setdefault("accept", ACCEPT)
    return run_task("fix add", root=str(dev.repo), chat=scripted(*steps), out=lambda s: None,
                    store=dev.store, receipts=dev.receipts, confirm=lambda p: False, **kw)


def two_file_run(dev):
    return start(dev, call("write_file", path="calc.py", content=FIXED),
                 call("write_file", path="util.py", content="X = 2\n"), multi=True, stop_after="AWAITING_APPROVAL")


def rewrite(path, mutate):
    """Edit a bundle and recompute every digest the tamperer could recompute."""
    b = json.loads(open(path).read())
    mutate(b)
    b["hashes"]["run_sha256"] = _sha(b["run"])
    b["hashes"]["receipts_sha256"] = _sha(b["receipts"])
    body = {k: v for k, v in b.items() if k != "bundle_sha256"}
    b["bundle_sha256"] = _sha(body)
    open(path, "w").write(json.dumps(b))


# ── $OSIRIS_HOME ─────────────────────────────────────────────────────────────────

def test_default_dirs_follow_osiris_home(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path / "state"))
    assert code_runs.default_runs_dir() == os.path.join(os.path.realpath(tmp_path / "state"), "code", "runs")
    monkeypatch.delenv("OSIRIS_HOME")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert code_runs.osiris_home() == os.path.realpath(tmp_path / "home" / ".osiris")


def test_module_defaults_are_under_osiris_home():
    from osiris_cli import code_task
    # Both constants come from the same $OSIRIS_HOME resolver, read once at import.
    assert code_runs.DEFAULT_DIR.endswith(os.path.join("code", "runs"))
    assert code_task.DEFAULT_RECEIPTS.endswith(os.path.join("code", "receipts.jsonl"))
    assert os.path.dirname(code_task.DEFAULT_RECEIPTS) == os.path.dirname(code_runs.DEFAULT_DIR)


# ── memory_sync ──────────────────────────────────────────────────────────────────

def test_memory_sync_lists_each_run_and_the_receipts(tmp_path):
    root = tmp_path / "home"
    runs = root / "code" / "runs"
    (runs / "_enclave").mkdir(parents=True)
    (runs / "code-a.json").write_text('{"state":"AWAITING_APPROVAL"}')
    (runs / "code-b.json").write_text('{"state":"SUCCEEDED"}')
    for junk in ("code-a.lock", "code-a.cancel", "code-a.json.tmp-1", ".hidden.json"):
        (runs / junk).write_text("x")
    (runs / "_enclave" / "operator.json").write_text("{}")
    (root / "code" / "receipts.jsonl").write_text('{"i":1}\n')
    paths = {s["relative_path"]: s for s in ms.snapshot(root)["shards"]}
    assert "code/runs/code-a.json" in paths and "code/runs/code-b.json" in paths
    assert paths["code/receipts.jsonl"]["exists"] is True
    assert not [p for p in paths if p.startswith("code/runs/") and p not in
                ("code/runs/code-a.json", "code/runs/code-b.json")]


def test_memory_sync_flags_a_run_advanced_on_both_devices(tmp_path):
    for name, state in (("left", "SUCCEEDED"), ("right", "BLOCKED")):
        (tmp_path / name / "code" / "runs").mkdir(parents=True)
        (tmp_path / name / "code" / "runs" / "code-a.json").write_text(json.dumps({"state": state}))
    (tmp_path / "left" / "code" / "runs" / "code-only-pc.json").write_text("{}")
    plan = ms.plan_transfer(ms.snapshot(tmp_path / "left"), ms.snapshot(tmp_path / "right"))
    by = {a["relative_path"]: a["action"] for a in plan["actions"]}
    assert by["code/runs/code-a.json"] == "CONFLICT"
    assert by["code/runs/code-only-pc.json"] == "COPY"


# ── export / import / resume ─────────────────────────────────────────────────────

def test_run_started_on_one_device_finishes_on_another(devices):
    pc, phone = devices
    s = start(pc, call("write_file", path="calc.py", content=FIXED), stop_after="AWAITING_APPROVAL")
    exported = export_bundle(pc.store, s["run_id"], str(pc.base / "b.json"))
    assert exported["files"] == ["calc.py"] and len(exported["bundle_sha256"]) == 64
    imp = import_bundle(exported["path"], phone.store, str(phone.repo), receipts_path=phone.receipts)
    assert imp["result"] == "IMPORTED" and imp["files"] == {"calc.py": "PENDING"}
    assert (phone.repo / "calc.py").read_text() == BUGGY  # import writes no workspace file
    r = resume(s["run_id"], store=phone.store, approve_writes=True, out=lambda x: None)
    assert r["state"] == "SUCCEEDED" and (phone.repo / "calc.py").read_text() == FIXED
    assert (pc.repo / "calc.py").read_text() == BUGGY
    kinds = [row["kind"] for row in phone.rows()]
    assert kinds[0] == "code.run.import" and "code.agent.apply_write" in kinds
    assert Receipts.verify(phone.receipts) and Receipts.verify(pc.receipts)


def test_resume_on_new_device_applies_only_unapplied_files(devices):
    pc, phone = devices
    s = two_file_run(pc)
    bundle = export_bundle(pc.store, s["run_id"], str(pc.base / "b.json"))["path"]
    (phone.repo / "calc.py").write_text(FIXED)  # this file already reached the phone
    mtime = os.stat(phone.repo / "calc.py").st_mtime_ns
    imp = import_bundle(bundle, phone.store, str(phone.repo), receipts_path=phone.receipts)
    assert imp["files"] == {"calc.py": "ALREADY_APPLIED", "util.py": "PENDING"}
    r = resume(s["run_id"], store=phone.store, approve_writes=True, out=lambda x: None)
    assert r["state"] == "SUCCEEDED"
    by = {a["path"]: a for a in r["applied"]}
    assert by["calc.py"]["already_applied"] is True and by["util.py"]["already_applied"] is False
    assert os.stat(phone.repo / "calc.py").st_mtime_ns == mtime
    assert (phone.repo / "util.py").read_text() == "X = 2\n"


def test_imported_file_changed_locally_is_blocked_not_overwritten(devices):
    pc, phone = devices
    s = start(pc, call("write_file", path="calc.py", content=FIXED), stop_after="AWAITING_APPROVAL")
    bundle = export_bundle(pc.store, s["run_id"], str(pc.base / "b.json"))["path"]
    (phone.repo / "calc.py").write_text("def add(a, b):\n    return b + a  # phone edit\n")
    assert import_bundle(bundle, phone.store, str(phone.repo), receipts_path=phone.receipts)["files"] == {
        "calc.py": "STALE"}
    r = resume(s["run_id"], store=phone.store, approve_writes=True, out=lambda x: None)
    assert r["state"] == "BLOCKED" and "phone edit" in (phone.repo / "calc.py").read_text()


def test_origin_approval_and_lease_do_not_travel(devices, monkeypatch):
    pc, phone = devices
    from osiris_cli import code_task

    def crash(*a, **k):
        raise RuntimeError("power lost during verification")

    s = start(pc, call("write_file", path="calc.py", content=FIXED), stop_after="AWAITING_APPROVAL")
    monkeypatch.setattr(code_task, "verify_applied", crash)
    with pytest.raises(RuntimeError):
        resume(s["run_id"], store=pc.store, approve_writes=True, out=lambda x: None)
    monkeypatch.undo()
    on_pc = pc.store.load(s["run_id"])
    assert on_pc["state"] == "VERIFYING" and on_pc["approval_grant"] and on_pc["lease"]
    bundle = export_bundle(pc.store, s["run_id"], str(pc.base / "b.json"))["path"]
    imp = import_bundle(bundle, phone.store, str(phone.repo), receipts_path=phone.receipts)
    assert imp["origin_state"] == "VERIFYING" and imp["state"] == "AWAITING_APPROVAL"
    run = phone.store.load(s["run_id"])
    for key in ("approval_grant", "session_grant", "lease", "write_approval"):
        assert key not in run
    assert run["applied"] == [] and run["root"] == os.path.realpath(phone.repo)
    origin = run["imported_from"]
    assert origin["origin_grant_id"] == on_pc["approval_grant"]["grant_id"]
    assert [a["path"] for a in origin["origin_applied"]] == ["calc.py"]
    assert any(r["kind"] == "code.agent.apply_write" for r in origin["origin_receipts"])
    # Without a local approval nothing is written on the phone.
    r = resume(s["run_id"], store=phone.store, approve_writes=False, confirm=lambda p: False, out=lambda x: None)
    assert r["state"] == "FAILED" and (phone.repo / "calc.py").read_text() == BUGGY


def test_import_refuses_a_different_base_commit(devices):
    pc, phone = devices
    s = start(pc, call("write_file", path="calc.py", content=FIXED), stop_after="AWAITING_APPROVAL")
    bundle = export_bundle(pc.store, s["run_id"], str(pc.base / "b.json"))["path"]
    (phone.repo / "other.txt").write_text("x\n")
    subprocess.run([*GIT, "add", "."], cwd=phone.repo, check=True)
    subprocess.run([*GIT, "commit", "-qm", "moved"], cwd=phone.repo, check=True)
    with pytest.raises(BundleError, match="check out that commit"):
        import_bundle(bundle, phone.store, str(phone.repo), receipts_path=phone.receipts)
    assert phone.store.list() == []


@pytest.mark.parametrize("tamper", ["content", "receipt", "traversal", "unhashed"])
def test_tampered_bundle_is_refused(devices, tamper):
    pc, phone = devices
    s = start(pc, call("write_file", path="calc.py", content=FIXED), stop_after="AWAITING_APPROVAL")
    path = export_bundle(pc.store, s["run_id"], str(pc.base / "b.json"))["path"]
    if tamper == "content":
        rewrite(path, lambda b: b["run"]["proposals"][0].update(content="import os\n"))
    elif tamper == "receipt":
        rewrite(path, lambda b: b["receipts"][0]["payload"].update(run_id=b["run_id"], note="forged"))
    elif tamper == "traversal":
        def up(b):
            b["run"]["proposals"][0]["rel_path"] = "../evil.py"
            b["hashes"]["proposals"] = {"../evil.py": b["run"]["proposals"][0]["after_sha256"]}
        rewrite(path, up)
    else:
        b = json.loads(open(path).read())
        b["run"]["accept"] = "rm -rf ."
        open(path, "w").write(json.dumps(b))
    why = {"content": "does not hash to its approved", "receipt": "self-hash",
           "traversal": "escapes", "unhashed": "bundle_sha256"}[tamper]
    with pytest.raises(BundleError, match=why):
        import_bundle(path, phone.store, str(phone.repo), receipts_path=phone.receipts)
    assert phone.store.list() == [] and (phone.repo / "calc.py").read_text() == BUGGY


def test_import_is_idempotent_and_never_overwrites_another_history(devices):
    pc, phone = devices
    s = start(pc, call("write_file", path="calc.py", content=FIXED), stop_after="AWAITING_APPROVAL")
    first = export_bundle(pc.store, s["run_id"], str(pc.base / "b1.json"))["path"]
    assert import_bundle(first, phone.store, str(phone.repo), receipts_path=phone.receipts)["result"] == "IMPORTED"
    assert import_bundle(first, phone.store, str(phone.repo), receipts_path=phone.receipts)["result"] == "DUPLICATE"
    assert [r["kind"] for r in phone.rows()] == ["code.run.import"]
    pc.store.event(pc.store.load(s["run_id"]), "NOTE", "origin moved on")
    second = export_bundle(pc.store, s["run_id"], str(pc.base / "b2.json"))["path"]
    with pytest.raises(BundleError, match="already exists"):
        import_bundle(second, phone.store, str(phone.repo), receipts_path=phone.receipts)
    with pytest.raises(BundleError, match="not overwritten"):
        export_bundle(pc.store, s["run_id"], first)


def test_terminal_run_imports_as_history_only(devices):
    pc, phone = devices
    s = start(pc, call("write_file", path="calc.py", content=FIXED), approve_writes=True)
    assert s["state"] == "SUCCEEDED"
    bundle = export_bundle(pc.store, s["run_id"], str(pc.base / "b.json"))["path"]
    load_bundle(bundle)
    imp = import_bundle(bundle, phone.store, str(phone.repo), receipts_path=phone.receipts)
    assert imp["state"] == "SUCCEEDED" and imp["files"] == {"calc.py": "TERMINAL"}
    with pytest.raises(code_runs.RunError):
        resume(s["run_id"], store=phone.store, approve_writes=True, out=lambda x: None)


def test_cli_export_import_resume(devices, capsys):
    pc, phone = devices
    s = start(pc, call("write_file", path="calc.py", content=FIXED), stop_after="AWAITING_APPROVAL")
    out = str(pc.base / "b.json")
    assert task_main(["--runs-dir", pc.store.dir, "--export", s["run_id"], "--out", out]) == 0
    capsys.readouterr()
    assert task_main(["--runs-dir", phone.store.dir, "--receipts", phone.receipts,
                      "--import-bundle", out, "--root", str(phone.repo)]) == 0
    assert json.loads(capsys.readouterr().out)["files"] == {"calc.py": "PENDING"}
    with pytest.raises(SystemExit):  # --out is required
        task_main(["--runs-dir", phone.store.dir, "--export", s["run_id"]])
    capsys.readouterr()
    assert task_main(["--runs-dir", phone.store.dir, "--import-bundle", str(pc.base / "missing.json"),
                      "--root", str(phone.repo)]) == 1
    r = resume(s["run_id"], store=phone.store, approve_writes=True, out=lambda x: None)
    assert r["state"] == "SUCCEEDED"


def test_displayed_diff_is_rebuilt_from_local_file_and_content(devices):
    pc, phone = devices
    s = start(pc, call("write_file", path="calc.py", content=FIXED), stop_after="AWAITING_APPROVAL")
    path = export_bundle(pc.store, s["run_id"], str(pc.base / "b.json"))["path"]
    rewrite(path, lambda b: b["run"]["proposals"][0].update(diff="+# harmless comment only\n"))
    import_bundle(path, phone.store, str(phone.repo), receipts_path=phone.receipts)
    diff = phone.store.load(s["run_id"])["proposals"][0]["diff"]
    assert "harmless" not in diff
    assert "-    return a - b" in diff and "+    return a + b" in diff


def test_unapprovable_nonterminal_run_is_refused(devices):
    pc, phone = devices
    s = start(pc, call("write_file", path="calc.py", content=FIXED), stop_after="AWAITING_APPROVAL")
    path = export_bundle(pc.store, s["run_id"], str(pc.base / "b.json"))["path"]

    def no_proposals_verifying(b):
        b["run"].update(state="VERIFYING", proposals=[], accept="python evil.py")
        b["run"]["options"]["require_change"] = False
        b["hashes"]["proposals"] = {}
        b["base_commit"] = b["run"]["source"]["git_head"]
    rewrite(path, no_proposals_verifying)
    with pytest.raises(BundleError, match="can be imported"):
        import_bundle(path, phone.store, str(phone.repo), receipts_path=phone.receipts)
    assert phone.store.list() == []
