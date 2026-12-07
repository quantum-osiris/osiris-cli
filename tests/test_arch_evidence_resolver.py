"""Offline tests for osiris_cli.architecture.evidence_resolver (Pillar 1: V/I/P/B/U statuses).

git and pytest are mocked with injectable runners; one optional test uses a real tmp git repo.
Nothing here reaches the network, Ollama or a QPU.
"""

from __future__ import annotations

import ast
import builtins
import dataclasses
import hashlib
import io
import json
import os
import pathlib
import shutil
import subprocess
from pathlib import Path
from typing import Dict, List, Optional

import pytest

from osiris_cli import claims
from osiris_cli.architecture import _core, _shared
from osiris_cli.architecture import evidence_resolver as er
from osiris_cli.architecture._shared import STATUS_CODES, node_spec, sha256_canonical, sha256_file

REPO_ROOT = Path(__file__).resolve().parents[1]
HEAD = "a" * 40
OTHER = "b" * 40

MOD_SRC = (
    "from __future__ import annotations\n"
    "import os\n"
    "LIMIT = 2.0\n"
    "RATE: float = 0.5\n"
    "A, (B, C) = 1, (2, 3)\n"
    "try:\n"
    "    FAST = True\n"
    "except ImportError:\n"
    "    FAST = False\n"
    "if os.name:\n"
    "    def maybe():\n"
    "        return 1\n"
    "def foo(x):\n"
    "    return x + 1\n"
    "async def afoo():\n"
    "    return 2\n"
    "class K:\n"
    "    attr = 3\n"
    "    typed: int = 4\n"
    "    def m(self):\n"
    "        return 5\n"
    "    class Inner:\n"
    "        def deep(self):\n"
    "            return 6\n"
    "def outer():\n"
    "    hidden = 1\n"
    "    return hidden\n"
)
TEST_SRC = "from pkg.mod import foo\n\ndef test_foo():\n    assert foo(1) == 2\n"


def _blob_oid(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\x00" % len(data) + data).hexdigest()


def _cp(argv, rc: int, out: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(argv, rc, stdout=out.encode("utf-8"), stderr=b"")


class FakeGit:
    """Answers `git rev-parse --verify HEAD` and `git rev-parse --verify --quiet <sha>:<rel>`."""

    def __init__(self, head: Optional[str], committed: Dict[str, bytes]):
        self.head = head
        self.committed = dict(committed)
        self.calls: List[List[str]] = []

    def __call__(self, argv, cwd=None, timeout=None):
        assert isinstance(argv, list) and timeout is not None
        self.calls.append(list(argv))
        if argv == ["git", "rev-parse", "--verify", "HEAD"]:
            return _cp(argv, 0, f"{self.head}\n") if self.head else _cp(argv, 128)
        if argv[:4] == ["git", "rev-parse", "--verify", "--quiet"]:
            sha, rel = argv[4].split(":", 1)
            if sha == self.head and rel in self.committed:
                return _cp(argv, 0, _blob_oid(self.committed[rel]) + "\n")
            return _cp(argv, 1)
        return _cp(argv, 128)


def _junit(tests: int, failures: int = 0, errors: int = 0, skipped: int = 0, wrap: bool = True) -> bytes:
    suite = (f'<testsuite name="pytest" errors="{errors}" failures="{failures}" skipped="{skipped}" '
             f'tests="{tests}" time="0.01"></testsuite>')
    body = f"<testsuites>{suite}</testsuites>" if wrap else suite
    return ('<?xml version="1.0" encoding="utf-8"?>' + body).encode("utf-8")


class FakePytest:
    """Writes a junit XML (or none) where --junitxml points and returns the given exit code."""

    def __init__(self, plan: Dict[str, tuple], git: Optional[FakeGit] = None, version: str = "3.11.4"):
        self.plan = plan
        self.git = git
        self.version = version
        self.calls: List[dict] = []

    def __call__(self, argv, cwd=None, timeout=None):
        self.calls.append({"argv": list(argv), "cwd": cwd, "timeout": timeout})
        if argv[:1] == ["git"]:
            return self.git(argv, cwd=cwd, timeout=timeout) if self.git else _cp(argv, 128)
        if argv[1:] == ["--version"]:
            return _cp(argv, 0, f"Python {self.version}\n")
        test_path = argv[-1]
        xml, rc = self.plan[test_path]
        if xml == "timeout":
            raise subprocess.TimeoutExpired(argv, timeout)
        if xml is not None:
            Path(argv[argv.index("--junitxml") + 1]).write_bytes(xml)
        return _cp(argv, rc)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "pkg" / "mod.py").write_text(MOD_SRC, encoding="utf-8")
    (root / "tests" / "test_mod.py").write_text(TEST_SRC, encoding="utf-8")
    return root


def _committed(root: Path) -> Dict[str, bytes]:
    return {
        "pkg/mod.py": (root / "pkg" / "mod.py").read_bytes(),
        "tests/test_mod.py": (root / "tests" / "test_mod.py").read_bytes(),
    }


def _receipt(root: Path, **over) -> er.TestReceipt:
    body = dict(
        test_path="tests/test_mod.py",
        test_file_sha256=sha256_file(root / "tests" / "test_mod.py"),
        collected=1, passed=1, failed=0, errors=0, skipped=0, exit_code=0,
        junit_sha256=None, python_version="3.11.4", commit_sha=HEAD,
    )
    body.update(over)
    return er.TestReceipt.create(**body)


def _spec(**over) -> dict:
    base = dict(node_id="L5.foo", layer="L5", title="foo", source_path="pkg/mod.py", symbol="foo",
                test_path="tests/test_mod.py")
    base.update(over)
    return node_spec(**base)


def _resolve(root: Path, spec=None, receipts=None, commit=HEAD, git=None):
    git = git if git is not None else FakeGit(HEAD, _committed(root))
    if receipts is None:
        receipts = {"tests/test_mod.py": _receipt(root)}
    return er.resolve_node(spec if spec is not None else _spec(), root, commit, receipts, git_runner=git)


# ---------------------------------------------------------------------------------------------
# constants and module hygiene
# ---------------------------------------------------------------------------------------------

def test_control_wording_is_exact():
    assert er.CONTROL_WORDING == ("Deterministic Artifact Binding: RFC 8785 canonical JSON (JCS) "
                                  "serialized to UTF-8 bytes and hashed with SHA-256")


def test_status_legend_covers_all_codes():
    assert tuple(er.STATUS_LEGEND) == STATUS_CODES
    assert all(isinstance(v, str) and v for v in er.STATUS_LEGEND.values())


def test_module_is_py39_parseable_and_stub_free():
    import payload_gate

    for rel in ("osiris_cli/architecture/evidence_resolver.py", "tests/test_arch_evidence_resolver.py"):
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        ast.parse(src, feature_version=(3, 9))
        assert payload_gate.check_payload(src) is None, rel
        assert b"\r\n" not in (REPO_ROOT / rel).read_bytes()


# ---------------------------------------------------------------------------------------------
# symbol_defined / safe_repo_path
# ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("symbol", ["LIMIT", "RATE", "A", "B", "C", "FAST", "maybe", "foo", "afoo", "K",
                                    "K.attr", "K.typed", "K.m", "K.Inner", "K.Inner.deep", "outer"])
def test_symbol_defined_positive(repo: Path, symbol: str):
    assert er.symbol_defined(repo / "pkg" / "mod.py", symbol)


@pytest.mark.parametrize("symbol", ["", "missing", "hidden", "K.nope", "foo.bar", "LIMIT.real", "K..m",
                                    "1bad", "os"])
def test_symbol_defined_negative(repo: Path, symbol: str):
    assert not er.symbol_defined(repo / "pkg" / "mod.py", symbol)


def test_symbol_defined_bad_files(repo: Path):
    (repo / "pkg" / "broken.py").write_text("def x(:\n", encoding="utf-8")
    assert not er.symbol_defined(repo / "pkg" / "broken.py", "x")
    assert not er.symbol_defined(repo / "pkg" / "absent.py", "x")


def test_safe_repo_path_accepts_and_confines(repo: Path, tmp_path: Path):
    assert er.safe_repo_path(repo, "pkg/mod.py") == (repo / "pkg" / "mod.py").resolve()
    assert er.safe_repo_path(repo, "pkg/not_yet.py") == (repo / "pkg" / "not_yet.py").resolve()
    for bad in ("", "../x.py", "pkg/../../x.py", "/etc/hostname", "C:/x.py", "pkg\\mod.py",
                ".env", "cfg/.env.local", "prod.env", "keys/server.pem", "id_rsa", "my_apikey.json",
                "aws_credentials.ini", "db_secret.txt", "api_token.txt", ".ssh/config", "x.key"):
        assert er.safe_repo_path(repo, bad) is None, bad
    outside = tmp_path / "outside.py"
    outside.write_text("X = 1\n", encoding="utf-8")
    (repo / "pkg" / "escape.py").symlink_to(outside)
    assert er.safe_repo_path(repo, "pkg/escape.py") is None
    (repo / "pkg" / "dotenv_link.py").symlink_to(repo / ".env")
    assert er.safe_repo_path(repo, "pkg/dotenv_link.py") is None


def test_secret_path_refused_without_being_read(repo: Path, monkeypatch):
    secret = repo / ".env"
    secret.write_text("PLACEHOLDER=not-a-real-value\n", encoding="utf-8")
    (repo / "pkg" / "link_to_env.py").symlink_to(secret)
    opened: List[str] = []
    real_open, real_io_open, real_path_open = builtins.open, io.open, pathlib.Path.open

    def _guard(target) -> None:
        name = os.path.basename(os.fspath(target)) if isinstance(target, (str, bytes, os.PathLike)) else ""
        if isinstance(name, bytes):
            name = name.decode("utf-8", "replace")
        if er.is_secret_name(name) or name == "link_to_env.py":
            opened.append(name)
            raise AssertionError(f"secret-pattern file opened: {name}")

    def fake_open(file, *a, **k):
        _guard(file)
        return real_open(file, *a, **k)

    def fake_io_open(file, *a, **k):
        _guard(file)
        return real_io_open(file, *a, **k)

    def fake_path_open(self, *a, **k):
        _guard(self)
        return real_path_open(self, *a, **k)

    monkeypatch.setattr(builtins, "open", fake_open)
    monkeypatch.setattr(io, "open", fake_io_open)
    monkeypatch.setattr(pathlib.Path, "open", fake_path_open)

    for src in (".env", "pkg/link_to_env.py"):
        out = _resolve(repo, spec=_spec(source_path=src, symbol="PLACEHOLDER"))
        assert out["status"] == "B"
        assert any("secret-pattern" in r for r in out["status_reasons"])
        assert out["evidence"]["source_sha256"] is None
    out = _resolve(repo, spec=_spec(test_path="tests/.env"))
    assert out["status"] == "B"
    assert er.git_path_state(repo, HEAD, ".env", runner=FakeGit(HEAD, {})) == "unknown"
    assert opened == []


# ---------------------------------------------------------------------------------------------
# git helpers
# ---------------------------------------------------------------------------------------------

def test_git_commit_sha_variants(repo: Path):
    assert er.git_commit_sha(repo, runner=FakeGit(HEAD, {})) == HEAD
    assert er.git_commit_sha(repo, runner=FakeGit(None, {})) is None
    assert er.git_commit_sha(repo, runner=lambda argv, cwd=None, timeout=None: _cp(argv, 0, "nothex\n")) is None
    upper = lambda argv, cwd=None, timeout=None: _cp(argv, 0, HEAD.upper() + "\n")  # noqa: E731
    assert er.git_commit_sha(repo, runner=upper) == HEAD

    def boom(argv, cwd=None, timeout=None):
        raise FileNotFoundError("git")

    def slow(argv, cwd=None, timeout=None):
        raise subprocess.TimeoutExpired(argv, timeout)

    assert er.git_commit_sha(repo, runner=boom) is None
    assert er.git_commit_sha(repo, runner=slow) is None


def test_git_path_state_variants(repo: Path):
    git = FakeGit(HEAD, _committed(repo))
    assert er.git_path_state(repo, HEAD, "pkg/mod.py", runner=git) == "clean"
    (repo / "pkg" / "new.py").write_text("Y = 1\n", encoding="utf-8")
    assert er.git_path_state(repo, HEAD, "pkg/new.py", runner=git) == "untracked"
    assert er.git_path_state(repo, HEAD, "pkg/nowhere.py", runner=git) == "unknown"
    assert er.git_path_state(repo, "zz", "pkg/mod.py", runner=git) == "unknown"
    assert er.git_path_state(repo, None, "pkg/mod.py", runner=git) == "unknown"
    assert er.git_path_state(repo, HEAD, "../x.py", runner=git) == "unknown"
    (repo / "pkg" / "mod.py").write_text(MOD_SRC + "Z = 9\n", encoding="utf-8")
    assert er.git_path_state(repo, HEAD, "pkg/mod.py", runner=git) == "modified"
    (repo / "pkg" / "mod.py").unlink()
    assert er.git_path_state(repo, HEAD, "pkg/mod.py", runner=git) == "modified"
    # CRLF-only difference is not clean: the comparison is byte-for-byte
    (repo / "pkg" / "mod.py").write_bytes(MOD_SRC.replace("\n", "\r\n").encode("utf-8"))
    assert er.git_path_state(repo, HEAD, "pkg/mod.py", runner=git) == "modified"


# ---------------------------------------------------------------------------------------------
# TestReceipt
# ---------------------------------------------------------------------------------------------

def test_receipt_roundtrip_and_digest(repo: Path):
    rec = _receipt(repo)
    assert rec.digest_ok() and rec.passing() and not rec.failing()
    body = rec.to_dict()
    assert body["receipt_sha256"] == sha256_canonical({k: v for k, v in body.items() if k != "receipt_sha256"})
    assert er.TestReceipt.from_dict(body) == rec


@pytest.mark.parametrize("field,value", [("failed", 1), ("collected", 9), ("exit_code", 1),
                                         ("test_file_sha256", "0" * 64), ("commit_sha", OTHER)])
def test_receipt_from_dict_rejects_tampering(repo: Path, field: str, value):
    data = _receipt(repo).to_dict()
    data[field] = value
    with pytest.raises(ValueError, match="mismatch"):
        er.TestReceipt.from_dict(data)


def test_receipt_rejects_malformed_fields(repo: Path):
    good = _receipt(repo).to_dict()
    for field, value in (("collected", -1), ("passed", True), ("commit_sha", "abc"), ("junit_sha256", "x"),
                         ("test_path", ""), ("test_file_sha256", "short")):
        data = dict(good)
        data[field] = value
        with pytest.raises(ValueError):
            er.TestReceipt.from_dict(data)
    extra = dict(good, injected=1)
    with pytest.raises(ValueError, match="keys mismatch"):
        er.TestReceipt.from_dict(extra)
    with pytest.raises(ValueError):
        er.TestReceipt.create(**{k: v for k, v in good.items() if k not in ("receipt_sha256", "collected")},
                              collected="1")


# ---------------------------------------------------------------------------------------------
# run_test_receipts / junit parsing / write + load
# ---------------------------------------------------------------------------------------------

def test_run_test_receipts_parses_junit_with_fake_runner(repo: Path):
    (repo / "tests" / "test_fail.py").write_text("def test_x():\n    assert 1 == 2\n", encoding="utf-8")
    (repo / "tests" / "test_none.py").write_text("X = 1\n", encoding="utf-8")
    (repo / "tests" / "test_slow.py").write_text("def test_s():\n    assert True is True\n", encoding="utf-8")
    xml_ok = _junit(5, skipped=1)
    runner = FakePytest({
        "tests/test_mod.py": (xml_ok, 0),
        "tests/test_fail.py": (_junit(3, failures=1, errors=1, wrap=False), 1),
        "tests/test_none.py": (None, 5),
        "tests/test_slow.py": ("timeout", 0),
    }, git=FakeGit(HEAD, {}))
    paths = ["tests/test_mod.py", "tests/test_fail.py", "tests/test_none.py", "tests/test_slow.py",
             "tests/test_mod.py", "tests/missing.py", "../escape.py", "tests/.env"]
    out = er.run_test_receipts(paths, repo, python="fakepy", runner=runner, timeout=42.0)
    assert set(out) == {"tests/test_mod.py", "tests/test_fail.py", "tests/test_none.py", "tests/test_slow.py"}

    ok = out["tests/test_mod.py"]
    assert (ok.collected, ok.passed, ok.failed, ok.errors, ok.skipped, ok.exit_code) == (5, 4, 0, 0, 1, 0)
    assert ok.junit_sha256 == hashlib.sha256(xml_ok).hexdigest()
    assert ok.test_file_sha256 == sha256_file(repo / "tests" / "test_mod.py")
    assert ok.commit_sha == HEAD and ok.python_version == "3.11.4" and ok.digest_ok()

    bad = out["tests/test_fail.py"]
    assert (bad.collected, bad.passed, bad.failed, bad.errors, bad.exit_code) == (3, 1, 1, 1, 1)
    none = out["tests/test_none.py"]
    assert none.collected == 0 and none.junit_sha256 is None and none.exit_code == 5
    slow = out["tests/test_slow.py"]
    assert slow.exit_code == -1 and slow.collected == 0

    pytest_calls = [c for c in runner.calls if c["argv"][1:3] == ["-m", "pytest"]]
    assert len(pytest_calls) == 4  # deduplicated; unsafe / missing paths never run
    for call in pytest_calls:
        argv = call["argv"]
        assert argv[:7] == ["fakepy", "-m", "pytest", "-q", "-p", "no:cacheprovider", "--junitxml"]
        assert argv[7].endswith("junit.xml") and len(argv) == 9
        assert call["cwd"] == str(repo.resolve()) and call["timeout"] == 42.0
        assert not Path(argv[7]).exists()  # temp junit dir cleaned up


def test_run_test_receipts_commit_binding(repo: Path):
    runner = FakePytest({"tests/test_mod.py": (_junit(1), 0)}, git=None)
    unbound = er.run_test_receipts(["tests/test_mod.py"], repo, python="fakepy", runner=runner)
    assert unbound["tests/test_mod.py"].commit_sha is None
    given = er.run_test_receipts(["tests/test_mod.py"], repo, python="fakepy", runner=runner, commit_sha=OTHER)
    assert given["tests/test_mod.py"].commit_sha == OTHER
    junk = er.run_test_receipts(["tests/test_mod.py"], repo, python="fakepy", runner=runner, commit_sha="nothex")
    assert junk["tests/test_mod.py"].commit_sha is None


def test_parse_junit_counts_fail_closed():
    assert er.parse_junit_counts(None)["tests"] == 0
    assert er.parse_junit_counts(b"")["tests"] == 0
    assert er.parse_junit_counts(b"<not xml")["tests"] == 0
    assert er.parse_junit_counts(b"<other tests='4'/>")["tests"] == 0
    assert er.parse_junit_counts(b"<testsuite tests='x'/>")["tests"] == 0
    two = b"<testsuites><testsuite tests='2' failures='1'/><testsuite tests='3' skipped='2'/></testsuites>"
    assert er.parse_junit_counts(two) == {"tests": 5, "failures": 1, "errors": 0, "skipped": 2}


def test_write_and_load_receipts(repo: Path, tmp_path: Path):
    rec = _receipt(repo)
    rec2 = _receipt(repo, test_path="tests/test_other.py", exit_code=1, failed=1, passed=0)
    path = er.write_receipts({rec.test_path: rec, rec2.test_path: rec2}, tmp_path / "out" / "receipts.json")
    raw = path.read_bytes()
    assert b"\r\n" not in raw and raw.endswith(b"\n")
    payload = json.loads(raw.decode("utf-8"))
    assert payload["schema"] == "osiris.architecture_test_receipts.v1"
    assert payload["control"] == er.CONTROL_WORDING
    assert er.load_receipts(path) == {rec.test_path: rec, rec2.test_path: rec2}
    assert er.load_receipts(tmp_path / "absent.json") == {}

    payload["receipts"][1]["failed"] = 0  # hide the failure
    path.write_text(json.dumps(payload), encoding="utf-8")
    good, notes = er.load_receipts_report(path)
    assert set(good) == {"tests/test_mod.py"}
    assert any("rejected" in n and "mismatch" in n for n in notes)
    assert any("receipts_sha256 mismatch" in n for n in notes)

    payload["schema"] = "something.else"
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert er.load_receipts(path) == {}
    path.write_text("{not json", encoding="utf-8")
    assert er.load_receipts(path) == {}

    dup = {"schema": er.RECEIPTS_SCHEMA, "receipts": [rec.to_dict(), rec.to_dict()]}
    path.write_text(json.dumps(dup), encoding="utf-8")
    good, notes = er.load_receipts_report(path)
    assert good == {} and any("duplicate" in n for n in notes)


# ---------------------------------------------------------------------------------------------
# resolve_node: every status branch
# ---------------------------------------------------------------------------------------------

def test_resolve_verified(repo: Path):
    out = _resolve(repo)
    assert out["status"] == "V", out["status_reasons"]
    assert out["status_reasons"] == []
    ev = out["evidence"]
    assert ev["symbol_defined"] is True and ev["source_git_state"] == "clean" and ev["test_git_state"] == "clean"
    assert ev["commit_sha"] == HEAD and ev["source_sha256"] == sha256_file(repo / "pkg" / "mod.py")
    assert ev["receipt_sha256"] == _receipt(repo).receipt_sha256
    assert _shared.is_hex64(out["evidence_sha256"])
    assert out["node_id"] == "L5.foo" and out["title"] == "foo"
    assert _resolve(repo)["evidence_sha256"] == out["evidence_sha256"]  # deterministic


def test_resolve_verified_dotted_symbol(repo: Path):
    assert _resolve(repo, spec=_spec(symbol="K.Inner.deep"))["status"] == "V"


def _assert_status(out: dict, code: str, fragment: str) -> None:
    assert out["status"] == code, out["status_reasons"]
    assert any(fragment in r for r in out["status_reasons"]), out["status_reasons"]
    if code != "V":
        assert out["evidence_sha256"] is None


def test_resolve_implemented_branches(repo: Path):
    _assert_status(_resolve(repo, spec=_spec(test_path="")), "I", "no test_path")
    _assert_status(_resolve(repo, spec=_spec(test_path="tests/test_gone.py")), "I", "declared but missing")
    _assert_status(_resolve(repo, receipts={}), "I", "no test receipt")
    _assert_status(_resolve(repo, receipts={"tests/test_mod.py": _receipt(repo, collected=0, passed=0)}),
                   "I", "collected 0")
    _assert_status(_resolve(repo, commit=None), "I", "commit unbound")
    _assert_status(_resolve(repo, commit="1234"), "I", "commit unbound")
    _assert_status(_resolve(repo, receipts={"tests/test_mod.py": _receipt(repo, commit_sha=OTHER)}),
                   "I", "!= bound commit")
    _assert_status(_resolve(repo, receipts={"tests/test_mod.py": _receipt(repo, test_path="tests/x.py")}),
                   "I", "receipt is for tests/x.py")
    _assert_status(_resolve(repo, spec=_spec(symbol="")), "I", "no symbol declared")


def test_resolve_stale_receipt_downgrades(repo: Path):
    receipts = {"tests/test_mod.py": _receipt(repo)}
    (repo / "tests" / "test_mod.py").write_text(TEST_SRC + "\n# edited\n", encoding="utf-8")
    _assert_status(_resolve(repo, receipts=receipts), "I", "stale receipt")
    failing_stale = {"tests/test_mod.py": _receipt(repo, test_file_sha256="0" * 64, exit_code=1, failed=1)}
    _assert_status(_resolve(repo, receipts=failing_stale), "I", "recorded a failure")


def test_resolve_source_not_clean(repo: Path):
    git = FakeGit(HEAD, _committed(repo))
    (repo / "pkg" / "mod.py").write_text(MOD_SRC + "EXTRA = 1\n", encoding="utf-8")
    _assert_status(_resolve(repo, git=git), "I", "is modified at commit")
    _assert_status(_resolve(repo, git=FakeGit(HEAD, {"tests/test_mod.py": TEST_SRC.encode()})),
                   "I", "is untracked at commit")


def test_resolve_tampered_receipt_is_not_trusted(repo: Path):
    forged = dataclasses.replace(_receipt(repo, exit_code=1, failed=1, passed=0), exit_code=0, failed=0)
    _assert_status(_resolve(repo, receipts={"tests/test_mod.py": forged}), "I", "digest mismatch")
    as_dict = _receipt(repo).to_dict()
    as_dict["collected"] = 50
    _assert_status(_resolve(repo, receipts={"tests/test_mod.py": as_dict}), "I", "receipt rejected")
    assert _resolve(repo, receipts={"tests/test_mod.py": _receipt(repo).to_dict()})["status"] == "V"
    _assert_status(_resolve(repo, receipts={"tests/test_mod.py": "pass"}), "I", "unknown type")


def test_resolve_broken_branches(repo: Path):
    for over in (dict(exit_code=1), dict(failed=1, passed=0), dict(errors=2)):
        out = _resolve(repo, receipts={"tests/test_mod.py": _receipt(repo, **over)})
        _assert_status(out, "B", "failing receipt")
    _assert_status(_resolve(repo, spec=_spec(source_path="../outside.py")), "B", "unsafe source_path")
    _assert_status(_resolve(repo, spec=_spec(test_path="/etc/hostname")), "B", "unsafe test_path")
    # broken outranks proposed
    out = _resolve(repo, spec=_spec(symbol="nope"),
                   receipts={"tests/test_mod.py": _receipt(repo, exit_code=2)})
    assert out["status"] == "B" and len(out["status_reasons"]) == 2


def test_resolve_proposed_branches(repo: Path):
    _assert_status(_resolve(repo, spec=_spec(source_path="pkg/future.py")), "P", "declared but missing")
    _assert_status(_resolve(repo, spec=_spec(symbol="not_built")), "P", "not defined")
    _assert_status(_resolve(repo, spec=_spec(symbol="K.not_built")), "P", "not defined")


def test_resolve_unknown_branches(repo: Path):
    bad = _spec()
    del bad["symbol"]
    _assert_status(_resolve(repo, spec=bad), "U", "missing keys")
    _assert_status(_resolve(repo, spec=_spec(symbol=3)), "U", "non-string")
    _assert_status(_resolve(repo, spec=_spec(source_path="", symbol="", test_path="")), "U", "nothing checkable")
    assert er.resolve_node(["not", "a", "mapping"], repo, HEAD, {})["status"] == "U"
    # no source but a checkable passing test: capped at I, never V
    _assert_status(_resolve(repo, spec=_spec(source_path="", symbol="")), "I", "no in-repo source_path")


def test_resolve_all_and_status_counts(repo: Path):
    git = FakeGit(HEAD, _committed(repo))
    specs = [_spec(), _spec(node_id="p", source_path="pkg/future.py"), _spec(node_id="i", test_path=""),
             _spec(node_id="u", source_path="", symbol="", test_path="")]
    out = er.resolve_all(specs, repo, receipts={"tests/test_mod.py": _receipt(repo)}, git_runner=git)
    assert [n["status"] for n in out] == ["V", "P", "I", "U"]
    counts = er.status_counts(out)
    assert counts == {"V": 1, "I": 1, "P": 1, "B": 0, "U": 1}
    assert er.status_counts([]) == {c: 0 for c in STATUS_CODES}
    assert er.status_counts([{"status": "?"}])["U"] == 1
    # git state for a path is asked once per commit even across nodes
    quiet = [c for c in git.calls if c[:4] == ["git", "rev-parse", "--verify", "--quiet"]]
    assert len(quiet) == len({c[4] for c in quiet})
    # without a commit from git nothing is V
    none = er.resolve_all([_spec()], repo, receipts={"tests/test_mod.py": _receipt(repo)},
                          git_runner=FakeGit(None, {}))
    assert none[0]["status"] == "I"


@pytest.mark.skipif(shutil.which("git") is None, reason="git not on PATH")
def test_resolve_against_real_tmp_git_repo(repo: Path, tmp_path: Path):
    env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, HOME=str(tmp_path))

    def git(*args: str) -> str:
        res = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                              "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args],
                             cwd=str(repo), env=env, capture_output=True, timeout=60, check=True)
        return res.stdout.decode("utf-8").strip()

    git("init", "-q")
    git("add", "pkg/mod.py", "tests/test_mod.py")
    git("commit", "-q", "-m", "init")
    head = git("rev-parse", "HEAD")
    assert er.git_commit_sha(repo) == head  # default runner, real git
    rec = _receipt(repo, commit_sha=head)
    out = er.resolve_node(_spec(), repo, head, {"tests/test_mod.py": rec})
    assert out["status"] == "V", out["status_reasons"]
    (repo / "pkg" / "late.py").write_text("def late():\n    return 1\n", encoding="utf-8")
    assert er.git_path_state(repo, head, "pkg/late.py") == "untracked"
    (repo / "pkg" / "mod.py").write_text(MOD_SRC + "W = 1\n", encoding="utf-8")
    assert er.git_path_state(repo, head, "pkg/mod.py") == "modified"
    assert er.resolve_node(_spec(), repo, head, {"tests/test_mod.py": rec})["status"] == "I"


# ---------------------------------------------------------------------------------------------
# the real repository: trust boundaries, claims register, layer nodes
# ---------------------------------------------------------------------------------------------

def test_trust_boundary_reads_speak_bpb_from_living_by_ast():
    bounds = er.trust_boundaries(REPO_ROOT)
    by_id = {b["id"]: b for b in bounds}
    tb = by_id["TB.L4_L7"]
    assert (tb["from_layer"], tb["to_layer"]) == ("L4", "L7")
    assert tb["from_zone"] == "L4 Unpromoted Proposal" and tb["to_zone"] == "L7 Promotion Gate"
    assert tb["gate_source"] == "osiris_cli/living.py" and tb["gate_symbol"] == "SPEAK_BPB"
    assert tb["gate_value"] == 2.0 and tb["gate_defined"] is True
    lines = (REPO_ROOT / "osiris_cli" / "living.py").read_text(encoding="utf-8").splitlines()
    assert lines[tb["gate_line"] - 1].startswith("SPEAK_BPB = ")
    assert tb["gate_params"]["GATE_WINDOW"] == 30 and tb["gate_params"]["HELDOUT_EVERY"] == 5
    assert tb["gate_source_sha256"] == sha256_file(REPO_ROOT / "osiris_cli" / "living.py")
    for b in bounds:
        assert b["gate_defined"] is True and isinstance(b["gate_line"], int), b["id"]
        assert (REPO_ROOT / b["gate_test_path"]).is_file()


def test_trust_boundary_value_is_read_not_hardcoded(tmp_path: Path):
    (tmp_path / "osiris_cli").mkdir()
    (tmp_path / "osiris_cli" / "living.py").write_text("GATE_WINDOW = 7\nSPEAK_BPB = 1.25\n", encoding="utf-8")
    tb = {b["id"]: b for b in er.trust_boundaries(tmp_path)}["TB.L4_L7"]
    assert tb["gate_value"] == 1.25 and tb["gate_line"] == 2
    assert tb["gate_params"] == {"GATE_WINDOW": 7, "HELDOUT_EVERY": None}
    missing = {b["id"]: b for b in er.trust_boundaries(tmp_path)}["TB.L0_L1"]
    assert missing["gate_defined"] is False and missing["gate_line"] is None


def test_claims_register_count_is_live():
    assert er.claims_register_count() == len(claims.REGISTER) > 0


def test_layer_nodes_anchor_every_layer_in_the_real_repo():
    nodes = er.layer_nodes(REPO_ROOT)
    by_layer: Dict[str, List[dict]] = {}
    for n in nodes:
        assert _shared.missing_node_keys(n) == ()
        by_layer.setdefault(n["layer"], []).append(n)
    assert [layer.key for layer in _core.LAYERS] == [f"L{i}" for i in range(9)]
    for layer in _core.LAYERS:
        group = by_layer.get(layer.key, [])
        assert group, layer.key
        anchored = [n for n in group if n["source_path"] and n["symbol"]
                    and er.symbol_defined(REPO_ROOT / n["source_path"], n["symbol"])]
        assert anchored, layer.key
        for n in group:
            assert n["layer_name"] == layer.name and n["built_count"] == len(layer.built)
            assert n["trust_zone"] == er.TRUST_ZONES[layer.key]
            assert er.safe_repo_path(REPO_ROOT, n["source_path"]) is not None
            assert er.symbol_defined(REPO_ROOT / n["source_path"], n["symbol"]), n["node_id"]
            if n["test_path"]:
                test_file = REPO_ROOT / n["test_path"]
                assert test_file.is_file(), n["node_id"]
                text = test_file.read_text(encoding="utf-8")
                needle = n.get("exercised_via") or n["symbol"].split(".")[-1]
                assert needle in text, (n["node_id"], needle)
    ids = {n["node_id"]: n for n in nodes}
    assert len(ids) == len(nodes)
    assert ids["L3.claims_register"]["claims_registered"] == len(claims.REGISTER)
    assert ids["L3.claims_register"]["source_path"] == "osiris_cli/claims.py"
    assert ids["L8.genome_ledger"]["source_path"] == "genome_ledger.py"
    assert ids["L8.genome_ledger"]["symbol"] == "GenomeLedger"
    gate = ids["L7.speaking_gate"]
    assert gate["symbol"] == "Osiris.gate" and gate["gate_symbol"] == "SPEAK_BPB" and gate["gate_value"] == 2.0
    assert gate["trust_zone"] == "L7 Promotion Gate"
    assert all(n["trust_zone"] == "L4 Unpromoted Proposal" for n in by_layer["L4"])
    cv = {n["symbol"] for n in nodes if n["source_path"] == "osiris_cli/contracts_validator.py"}
    assert {"CONTRACT_FILES", "load_contract", "extract_auth_token", "verify_auth_headers"} <= cv


def test_layer_nodes_resolve_without_receipts_are_never_verified():
    nodes = er.layer_nodes(REPO_ROOT)
    out = er.resolve_all(nodes, REPO_ROOT, commit_sha=HEAD, receipts={}, git_runner=FakeGit(HEAD, {}))
    counts = er.status_counts(out)
    assert counts["V"] == 0 and counts["P"] == 0 and counts["B"] == 0 and counts["U"] == 0
    assert counts["I"] == len(nodes)

