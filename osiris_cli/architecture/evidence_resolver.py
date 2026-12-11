"""Evidence resolver for the verification-aware architecture map (Pillar 1).

Every architecture node (a NodeSpec dict, see `_shared.NODE_SPEC_KEYS`) is given one status
code, computed by deterministic code from things that can be re-checked:

    V  verified     source + symbol exist, a passing test receipt (collected > 0) is bound to
                    the current test-file bytes and to a 40-hex commit at which the source file
                    is clean, and the whole binding hashes to a 64-hex evidence digest
    I  implemented  source + symbol exist, but some part of the V binding is missing or stale
    P  proposed     the declared source file or symbol does not exist (not built)
    B  broken       the test receipt is failing, or a declared path is unsafe / secret-pattern
    U  unknown      malformed spec, or no in-repo source and nothing checkable

No model is consulted. Target modules are inspected with `ast`, never imported (importing the
REPL or the Termux console has side effects). Every subprocess (git, pytest) goes through an
injectable `runner(argv, cwd=..., timeout=...)` with a timeout and without a shell, so tests
mock it. Every digest goes through `_shared.sha256_canonical` (RFC 8785 JCS, fail-closed) or,
for raw file bytes, `_shared.sha256_file`. Paths matching the credential non-read patterns of
AGENTS.md section 4 are refused by name before any open().
"""

from __future__ import annotations

import ast
import fnmatch
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, fields
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ._shared import (
    NODE_SPEC_KEYS,
    STATUS_CODES,
    is_hex64,
    missing_node_keys,
    node_spec,
    sha256_canonical,
    sha256_file,
)

CONTROL_WORDING = ("Deterministic Artifact Binding: RFC 8785 canonical JSON (JCS) serialized to "
                   "UTF-8 bytes and hashed with SHA-256")

STATUS_LEGEND: Dict[str, str] = {
    "V": ("Verified: source and symbol exist, a passing receipt (collected > 0) is bound to the current "
          "test-file bytes and to a commit at which the source file is clean"),
    "I": "Implemented, not verified: source and symbol exist, but the receipt / commit binding is missing or stale",
    "P": "Proposed / not built: the declared source file or symbol does not exist",
    "B": "Broken: the bound test receipt is failing, or a declared path is unsafe or secret-pattern",
    "U": "Unknown: malformed node spec, or no in-repo source and nothing checkable",
}

RECEIPTS_SCHEMA = "osiris.architecture_test_receipts.v1"
EVIDENCE_SCHEMA = "osiris.architecture_node_evidence.v1"
GIT_TIMEOUT = 30.0
PY_VERSION_TIMEOUT = 60.0
GIT_STATES: Tuple[str, ...] = ("clean", "modified", "untracked", "unknown")

TRUST_ZONES: Dict[str, str] = {
    "L0": "L0 Untrusted Intake",
    "L1": "L1 Deterministic Routing",
    "L2": "L2 Governed Orchestration",
    "L3": "L3 Evidence Firewall",
    "L4": "L4 Unpromoted Proposal",
    "L5": "L5 Verification Sandbox",
    "L6": "L6 Benchmark Measurement",
    "L7": "L7 Promotion Gate",
    "L8": "L8 Append-only Ledger",
}

_HEX40 = re.compile(r"^[0-9a-f]{40}$")
_SEVERITY = {"V": 0, "I": 1, "P": 2, "B": 3}

# AGENTS.md section 4 / GEMINI.md credential non-read rule, matched per path part, lowercase.
_SECRET_GLOBS: Tuple[str, ...] = (
    ".env", ".env.*", "*.env", "*.env.*", "*apikey*", "*credential*", "*secret*", "*token*",
    "id_rsa*", "id_ed25519*", "id_ecdsa*", "*.pem", "*.key", "*.p12", "*.pfx", ".netrc",
    ".git-credentials", ".ssh", ".aws", ".gnupg",
)

Runner = Callable[..., Any]


# --------------------------------------------------------------------------------------------
# Path confinement
# --------------------------------------------------------------------------------------------

def is_secret_name(name: str) -> bool:
    """True when a single path component matches a credential non-read pattern."""
    low = str(name).lower()
    return any(fnmatch.fnmatchcase(low, pat) for pat in _SECRET_GLOBS)


def _secret_parts(parts: Iterable[str]) -> bool:
    return any(is_secret_name(p) for p in parts)


def _classify_repo_path(repo_root: Any, rel: Any) -> Tuple[Optional[Path], str]:
    """(resolved path, "") when `rel` is a safe repo-relative path, else (None, reason).

    Only names are inspected; nothing is opened. The path need not exist."""
    if not isinstance(rel, str) or not rel.strip():
        return None, "empty path"
    if "\x00" in rel:
        return None, "NUL byte in path"
    if "\\" in rel:
        return None, "non-POSIX separator in path"
    if rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
        return None, "absolute path (must be repo-relative)"
    pure = PurePosixPath(rel)
    if ".." in pure.parts:
        return None, "'..' traversal refused"
    if _secret_parts(pure.parts):
        return None, "secret-pattern name refused (never read)"
    try:
        root = Path(repo_root).resolve()
        cand = root.joinpath(*pure.parts).resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        return None, f"path does not resolve ({type(exc).__name__})"
    if not cand.is_relative_to(root):
        return None, "resolves outside repo_root (symlink escape refused)"
    if _secret_parts(cand.relative_to(root).parts):
        return None, "resolves to a secret-pattern name (refused, never read)"
    return cand, ""


def safe_repo_path(repo_root: Any, rel: Any) -> Optional[Path]:
    """Resolved path of repo-relative `rel` confined to `repo_root`, or None when unsafe.

    Rejects empty / absolute / '..' paths, symlinks resolving outside the root and every
    credential-pattern name (before and after resolution). Never opens the file."""
    path, _why = _classify_repo_path(repo_root, rel)
    return path


def _norm_rel(rel: str) -> str:
    return PurePosixPath(rel).as_posix()


# --------------------------------------------------------------------------------------------
# Static (AST) symbol inspection
# --------------------------------------------------------------------------------------------

def _parse_module(path: Path) -> Optional[ast.Module]:
    if is_secret_name(Path(path).name):
        return None
    try:
        data = Path(path).read_bytes()
        return ast.parse(data, filename=str(path))
    except (OSError, SyntaxError, ValueError, RecursionError, MemoryError):
        return None


def _target_names(target: ast.AST) -> List[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        out: List[str] = []
        for elt in target.elts:
            out.extend(_target_names(elt))
        return out
    if isinstance(target, ast.Starred):
        return _target_names(target.value)
    return []


def _lookup_in_body(body: Sequence[ast.stmt], name: str) -> Optional[ast.stmt]:
    """First statement in `body` defining `name`, descending into if/try/with blocks but not
    into function or class bodies."""
    for stmt in body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if stmt.name == name:
                return stmt
            continue
        if isinstance(stmt, ast.Assign):
            if any(name in _target_names(t) for t in stmt.targets):
                return stmt
            continue
        if isinstance(stmt, ast.AnnAssign):
            if name in _target_names(stmt.target):
                return stmt
            continue
        nested: List[ast.stmt] = []
        for attr in ("body", "orelse", "finalbody"):
            val = getattr(stmt, attr, None)
            if isinstance(val, list):
                nested.extend(s for s in val if isinstance(s, ast.stmt))
        for handler in getattr(stmt, "handlers", None) or ():
            nested.extend(s for s in getattr(handler, "body", ()) if isinstance(s, ast.stmt))
        if nested:
            found = _lookup_in_body(nested, name)
            if found is not None:
                return found
    return None


def _find_symbol(tree: ast.Module, symbol: str) -> Optional[ast.stmt]:
    parts = symbol.split(".")
    if not parts or not all(p.isidentifier() for p in parts):
        return None
    body: Sequence[ast.stmt] = tree.body
    node: Optional[ast.stmt] = None
    for i, part in enumerate(parts):
        node = _lookup_in_body(body, part)
        if node is None:
            return None
        if i < len(parts) - 1:
            if not isinstance(node, ast.ClassDef):
                return None
            body = node.body
    return node


def symbol_defined(path: Path, symbol: str) -> bool:
    """True when `symbol` is defined at module level of the Python file `path` (def, async def,
    class, plain / tuple / annotated assignment, incl. inside top-level if/try/with), or as a
    dotted `Class.member` / `Outer.Inner.member`. Static: the module is parsed, never imported."""
    if not isinstance(symbol, str) or not symbol:
        return False
    tree = _parse_module(Path(path))
    if tree is None:
        return False
    return _find_symbol(tree, symbol) is not None


def _symbol_line_and_value(path: Path, symbol: str, want_value: bool) -> Tuple[bool, Optional[int], Any]:
    """(defined, line, literal value or None) for `symbol` in `path`, by AST."""
    tree = _parse_module(path)
    if tree is None:
        return False, None, None
    node = _find_symbol(tree, symbol)
    if node is None:
        return False, None, None
    value: Any = None
    if want_value and isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
        try:
            value = ast.literal_eval(node.value)
        except (ValueError, TypeError, SyntaxError, RecursionError):
            value = None
    return True, int(node.lineno), value


# --------------------------------------------------------------------------------------------
# Subprocess plumbing (git, pytest) -- injectable runner, timeout, no shell
# --------------------------------------------------------------------------------------------

def _default_runner(argv: Sequence[str], cwd: Optional[str] = None, timeout: Optional[float] = None) -> Any:
    return subprocess.run(list(argv), cwd=cwd, capture_output=True, timeout=timeout, shell=False, check=False)


def _invoke(runner: Optional[Runner], argv: Sequence[str], cwd: Any, timeout: float) -> Any:
    fn = runner if runner is not None else _default_runner
    try:
        return fn(list(argv), cwd=str(cwd), timeout=timeout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _stdout_text(res: Any) -> str:
    out = getattr(res, "stdout", None)
    if isinstance(out, bytes):
        return out.decode("utf-8", errors="replace")
    if isinstance(out, str):
        return out
    return ""


def _returncode(res: Any) -> Optional[int]:
    rc = getattr(res, "returncode", None)
    if isinstance(rc, int) and not isinstance(rc, bool):
        return rc
    return None


def git_commit_sha(repo_root: Any, runner: Optional[Runner] = None) -> Optional[str]:
    """40-hex HEAD commit of `repo_root`, or None when git is unavailable / output is not 40-hex."""
    res = _invoke(runner, ["git", "rev-parse", "--verify", "HEAD"], repo_root, GIT_TIMEOUT)
    if res is None or _returncode(res) != 0:
        return None
    sha = _stdout_text(res).strip().lower()
    return sha if _HEX40.match(sha) else None


def _git_blob_oid(path: Path, oid_len: int) -> Optional[str]:
    """Git blob id of the raw working-tree bytes (no clean/smudge or EOL filters: strict)."""
    data = path.read_bytes()
    header = b"blob %d\x00" % len(data)
    if oid_len == 40:
        return hashlib.sha1(header + data, usedforsecurity=False).hexdigest()  # git object id only
    if oid_len == 64:
        return hashlib.sha256(header + data).hexdigest()
    return None


def git_path_state(repo_root: Any, commit_sha: Any, rel: Any, runner: Optional[Runner] = None,
                   timeout: float = GIT_TIMEOUT) -> str:
    """"clean" | "modified" | "untracked" | "unknown" for repo-relative `rel` against `commit_sha`.

    clean: tracked at the commit AND the working-tree bytes equal the committed blob (compared
    byte-for-byte, no EOL normalisation). untracked: not in the commit but present on disk.
    unknown: commit not 40-hex, unsafe path, git unavailable, or a directory."""
    if not isinstance(commit_sha, str) or not _HEX40.match(commit_sha):
        return "unknown"
    path, _why = _classify_repo_path(repo_root, rel)
    if path is None:
        return "unknown"
    res = _invoke(runner, ["git", "rev-parse", "--verify", "--quiet", f"{commit_sha}:{_norm_rel(rel)}"],
                  repo_root, timeout)
    rc = _returncode(res)
    if res is None or rc is None:
        return "unknown"
    if rc != 0:
        return "untracked" if path.is_file() else "unknown"
    if path.is_dir():
        return "unknown"
    if not path.is_file():
        return "modified"  # tracked at the commit, deleted or replaced in the working tree
    oid = _stdout_text(res).strip().lower()
    if not re.match(r"^[0-9a-f]+$", oid):
        return "unknown"
    try:
        current = _git_blob_oid(path, len(oid))
    except OSError:
        return "unknown"
    if current is None:
        return "unknown"
    return "clean" if current == oid else "modified"


# --------------------------------------------------------------------------------------------
# Test receipts
# --------------------------------------------------------------------------------------------

def _is_count(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


@dataclass(frozen=True)
class TestReceipt:
    """One pytest run of one test file, bound to the file bytes and the commit."""

    __test__ = False  # not a pytest test class

    test_path: str
    test_file_sha256: str
    collected: int
    passed: int
    failed: int
    errors: int
    skipped: int
    exit_code: int
    junit_sha256: Optional[str]
    python_version: str
    commit_sha: Optional[str]
    receipt_sha256: str = ""

    def body(self) -> Dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self) if f.name != "receipt_sha256"}

    def compute_sha256(self) -> str:
        return sha256_canonical(self.body())

    def digest_ok(self) -> bool:
        return not _validate_receipt_body(self.body()) and self.receipt_sha256 == self.compute_sha256()

    def passing(self) -> bool:
        return self.exit_code == 0 and self.failed == 0 and self.errors == 0 and self.collected > 0

    def failing(self) -> bool:
        return self.exit_code != 0 or self.failed > 0 or self.errors > 0

    @classmethod
    def create(cls, **body: Any) -> "TestReceipt":
        """Validate the body fields and seal them with receipt_sha256."""
        body.pop("receipt_sha256", None)
        problems = _validate_receipt_body(body)
        if problems:
            raise ValueError("invalid test receipt: " + "; ".join(problems))
        return cls(receipt_sha256=sha256_canonical(body), **body)

    def to_dict(self) -> Dict[str, Any]:
        out = self.body()
        out["receipt_sha256"] = self.receipt_sha256
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "TestReceipt":
        """Rebuild a receipt; recomputes the digest and raises ValueError on any mismatch."""
        if not isinstance(data, Mapping):
            raise ValueError("receipt is not a mapping")
        names = [f.name for f in fields(cls)]
        unknown = sorted(set(data) - set(names))
        absent = sorted(set(names) - set(data))
        if unknown or absent:
            raise ValueError(f"receipt keys mismatch (unknown={unknown}, missing={absent})")
        body = {k: data[k] for k in names if k != "receipt_sha256"}
        problems = _validate_receipt_body(body)
        if problems:
            raise ValueError("invalid test receipt: " + "; ".join(problems))
        expected = sha256_canonical(body)
        if data["receipt_sha256"] != expected:
            raise ValueError("receipt_sha256 mismatch: receipt was altered after sealing")
        return cls(receipt_sha256=expected, **body)


def _validate_receipt_body(body: Mapping[str, Any]) -> List[str]:
    problems: List[str] = []
    tp = body.get("test_path")
    if not isinstance(tp, str) or not tp:
        problems.append("test_path must be a non-empty string")
    if not is_hex64(body.get("test_file_sha256")):
        problems.append("test_file_sha256 must be 64-hex")
    for key in ("collected", "passed", "failed", "errors", "skipped"):
        if not _is_count(body.get(key)):
            problems.append(f"{key} must be a non-negative int")
    ec = body.get("exit_code")
    if not isinstance(ec, int) or isinstance(ec, bool):
        problems.append("exit_code must be an int")
    js = body.get("junit_sha256")
    if js is not None and not is_hex64(js):
        problems.append("junit_sha256 must be 64-hex or null")
    if not isinstance(body.get("python_version"), str):
        problems.append("python_version must be a string")
    cs = body.get("commit_sha")
    if cs is not None and not (isinstance(cs, str) and _HEX40.match(cs)):
        problems.append("commit_sha must be 40-hex or null")
    return problems


def _int_attr(el: ET.Element, name: str) -> Optional[int]:
    raw = el.get(name, "0")
    try:
        val = int(str(raw).strip())
    except ValueError:
        return None
    return val if val >= 0 else None


def parse_junit_counts(xml_bytes: Optional[bytes]) -> Dict[str, int]:
    """{tests, failures, errors, skipped} summed over <testsuite> elements; zeros when the XML
    is missing, empty, unparseable or carries a malformed count (fail closed: collected 0)."""
    zero = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    if not xml_bytes:
        return dict(zero)
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return dict(zero)
    if root.tag == "testsuite":
        suites = [root]
    elif root.tag == "testsuites":
        suites = [el for el in root if el.tag == "testsuite"] or [root]
    else:
        return dict(zero)
    total = dict(zero)
    for suite in suites:
        for key in total:
            val = _int_attr(suite, key)
            if val is None:
                return dict(zero)
            total[key] += val
    return total


def _python_version(python: str, runner: Optional[Runner]) -> str:
    if python == sys.executable:
        return platform.python_version()
    res = _invoke(runner, [python, "--version"], os.getcwd(), PY_VERSION_TIMEOUT)
    if res is None or _returncode(res) != 0:
        return "unknown"
    text = _stdout_text(res) or ""
    if not text:
        err = getattr(res, "stderr", None)
        text = err.decode("utf-8", errors="replace") if isinstance(err, bytes) else (err or "")
    m = re.search(r"Python\s+(\S+)", text)
    return m.group(1) if m else "unknown"


def run_test_receipts(test_paths: Iterable[str], repo_root: Any, python: str = sys.executable,
                      runner: Optional[Runner] = None, timeout: float = 1800.0,
                      commit_sha: Optional[str] = None) -> Dict[str, TestReceipt]:
    """Run pytest once per test file and seal a TestReceipt for each.

    argv: [python, -m, pytest, -q, -p, no:cacheprovider, --junitxml, <tmp>, test_path], no shell,
    cwd=repo_root. Counts come from the junit XML only (collected = tests; passed = tests -
    failures - errors - skipped); a missing XML gives collected 0. Unsafe (secret-pattern,
    escaping) or missing test paths are skipped, never run. commit_sha=None asks git for HEAD
    through the same runner; a non-40-hex value is recorded as unbound (None)."""
    root = Path(repo_root).resolve()
    if commit_sha is None:
        commit_sha = git_commit_sha(root, runner=runner)
    elif not (isinstance(commit_sha, str) and _HEX40.match(commit_sha)):
        commit_sha = None
    py_version = _python_version(python, runner)
    out: Dict[str, TestReceipt] = {}
    for rel in dict.fromkeys(test_paths):
        path, _why = _classify_repo_path(root, rel)
        if path is None or not path.is_file():
            continue
        key = _norm_rel(rel)
        test_sha = sha256_file(path)
        with tempfile.TemporaryDirectory(prefix="osiris-junit-") as td:
            xml_path = Path(td) / "junit.xml"
            argv = [python, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--junitxml", str(xml_path), key]
            res = _invoke(runner, argv, root, timeout)
            rc = _returncode(res) if res is not None else None
            exit_code = rc if rc is not None else -1
            xml_bytes = xml_path.read_bytes() if xml_path.is_file() else None
        counts = parse_junit_counts(xml_bytes)
        tests = counts["tests"]
        passed = max(0, tests - counts["failures"] - counts["errors"] - counts["skipped"])
        out[key] = TestReceipt.create(
            test_path=key,
            test_file_sha256=test_sha,
            collected=tests,
            passed=passed,
            failed=counts["failures"],
            errors=counts["errors"],
            skipped=counts["skipped"],
            exit_code=exit_code,
            junit_sha256=hashlib.sha256(xml_bytes).hexdigest() if xml_bytes else None,
            python_version=py_version,
            commit_sha=commit_sha,
        )
    return out


def write_receipts(receipts: Mapping[str, TestReceipt], path: Any) -> Path:
    """Write receipts as UTF-8 / LF JSON (schema osiris.architecture_test_receipts.v1), atomically."""
    entries = [receipts[k].to_dict() for k in sorted(receipts)]
    payload = {
        "schema": RECEIPTS_SCHEMA,
        "control": CONTROL_WORDING,
        "receipts": entries,
        "receipts_sha256": sha256_canonical(entries),
    }
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".receipts-", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(text.encode("utf-8"))
        os.replace(tmp_name, target)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return target


def load_receipts_report(path: Any) -> Tuple[Dict[str, TestReceipt], List[str]]:
    """(trusted receipts by test_path, rejection notes). Missing file -> ({}, []). Any entry whose
    digest, fields or keys do not check out is dropped and noted, never trusted."""
    p = Path(path)
    if not p.is_file():
        return {}, []
    try:
        payload = json.loads(p.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return {}, [f"receipts file unreadable: {type(exc).__name__}"]
    if not isinstance(payload, dict) or payload.get("schema") != RECEIPTS_SCHEMA:
        return {}, [f"receipts file schema is not {RECEIPTS_SCHEMA}"]
    entries = payload.get("receipts")
    if not isinstance(entries, list):
        return {}, ["receipts file has no receipts list"]
    notes: List[str] = []
    if payload.get("receipts_sha256") != sha256_canonical(entries):
        notes.append("receipts_sha256 mismatch: list was altered (entries checked individually)")
    good: Dict[str, TestReceipt] = {}
    dup: set = set()
    for i, entry in enumerate(entries):
        try:
            rec = TestReceipt.from_dict(entry)
        except ValueError as exc:
            notes.append(f"entry {i} rejected: {exc}")
            continue
        if rec.test_path in good or rec.test_path in dup:
            dup.add(rec.test_path)
            good.pop(rec.test_path, None)
            notes.append(f"entry {i} rejected: duplicate receipt for {rec.test_path}")
            continue
        good[rec.test_path] = rec
    return good, notes


def load_receipts(path: Any) -> Dict[str, TestReceipt]:
    """Trusted receipts from `path` (see load_receipts_report); missing file -> {}."""
    good, _notes = load_receipts_report(path)
    return good


# --------------------------------------------------------------------------------------------
# Node resolution
# --------------------------------------------------------------------------------------------

def _coerce_receipt(obj: Any) -> Tuple[Optional[TestReceipt], str]:
    if isinstance(obj, TestReceipt):
        if obj.digest_ok():
            return obj, ""
        return None, "receipt digest mismatch (tampered or unsealed); ignored"
    if isinstance(obj, Mapping):
        try:
            return TestReceipt.from_dict(obj), ""
        except ValueError as exc:
            return None, f"receipt rejected ({exc}); ignored"
    return None, "receipt has an unknown type; ignored"


def _empty_evidence(commit_sha: Any) -> Dict[str, Any]:
    return {
        "source_sha256": None,
        "symbol_defined": False,
        "test_file_sha256": None,
        "receipt_sha256": None,
        "commit_sha": commit_sha if isinstance(commit_sha, str) and _HEX40.match(commit_sha) else None,
        "source_git_state": "unknown",
        "test_git_state": "unknown",
    }


def resolve_node(spec: Mapping[str, Any], repo_root: Any, commit_sha: Optional[str],
                 receipts: Optional[Mapping[str, Any]], git_runner: Optional[Runner] = None,
                 *, _git_cache: Optional[Dict[Tuple[str, str], str]] = None) -> Dict[str, Any]:
    """Spec copy + status, status_reasons, evidence and evidence_sha256 (see module docstring)."""
    out: Dict[str, Any] = dict(spec) if isinstance(spec, Mapping) else {}
    evidence = _empty_evidence(commit_sha)
    out["evidence"] = evidence
    out["evidence_sha256"] = None

    if not isinstance(spec, Mapping):
        out.update(status="U", status_reasons=["malformed spec: not a mapping"])
        return out
    missing = missing_node_keys(spec)
    bad_types = [k for k in NODE_SPEC_KEYS if k in spec and not isinstance(spec[k], str)]
    if missing or bad_types:
        reasons = []
        if missing:
            reasons.append(f"malformed spec: missing keys {list(missing)}")
        if bad_types:
            reasons.append(f"malformed spec: non-string values for {bad_types}")
        out.update(status="U", status_reasons=reasons)
        return out

    root = Path(repo_root)
    cache = _git_cache if _git_cache is not None else {}
    commit_ok = bool(evidence["commit_sha"])
    findings: List[Tuple[str, str]] = []
    src_rel, symbol, test_rel = spec["source_path"], spec["symbol"], spec["test_path"]

    def git_state(rel: str) -> str:
        if not commit_ok:
            return "unknown"
        key = (evidence["commit_sha"], _norm_rel(rel))
        if key not in cache:
            cache[key] = git_path_state(root, evidence["commit_sha"], rel, runner=git_runner)
        return cache[key]

    # ---- source + symbol
    source_ok = False
    if not src_rel:
        if not test_rel:
            out.update(status="U", status_reasons=["no in-repo source_path and no test_path: nothing checkable"])
            return out
        findings.append(("I", "no in-repo source_path declared: cannot bind source"))
    else:
        src_path, why = _classify_repo_path(root, src_rel)
        if src_path is None:
            findings.append(("B", f"unsafe source_path {src_rel!r}: {why}"))
        elif not src_path.is_file():
            findings.append(("P", f"source_path {src_rel} declared but missing (not built)"))
        else:
            evidence["source_sha256"] = sha256_file(src_path)
            if not symbol:
                findings.append(("I", "no symbol declared: nothing to anchor in source"))
            elif symbol_defined(src_path, symbol):
                evidence["symbol_defined"] = True
                source_ok = True
            else:
                findings.append(("P", f"symbol {symbol} not defined in {src_rel} (proposed / not built)"))
            evidence["source_git_state"] = git_state(src_rel)
            if not commit_ok:
                findings.append(("I", "commit unbound: no 40-hex commit_sha"))
            elif evidence["source_git_state"] != "clean":
                findings.append(("I", f"source {src_rel} is {evidence['source_git_state']} at commit "
                                      f"{evidence['commit_sha'][:12]}"))

    # ---- test file + receipt
    receipt_ok = False
    if not test_rel:
        findings.append(("I", "no test_path declared"))
    else:
        test_path, why = _classify_repo_path(root, test_rel)
        if test_path is None:
            findings.append(("B", f"unsafe test_path {test_rel!r}: {why}"))
        elif not test_path.is_file():
            findings.append(("I", f"test_path {test_rel} declared but missing"))
        else:
            current_sha = sha256_file(test_path)
            evidence["test_file_sha256"] = current_sha
            evidence["test_git_state"] = git_state(test_rel)
            key = _norm_rel(test_rel)
            raw = (receipts or {}).get(key)
            if raw is None:
                findings.append(("I", f"no test receipt for {key}"))
            else:
                rec, why_r = _coerce_receipt(raw)
                if rec is None:
                    findings.append(("I", why_r))
                else:
                    evidence["receipt_sha256"] = rec.receipt_sha256
                    if rec.test_path != key:
                        findings.append(("I", f"receipt is for {rec.test_path}, not {key}"))
                    elif rec.test_file_sha256 != current_sha:
                        prior = " (it recorded a failure)" if rec.failing() else ""
                        findings.append(("I", f"stale receipt: test file {key} changed since the run{prior}"))
                    elif rec.failing():
                        findings.append(("B", f"failing receipt for {key}: exit_code={rec.exit_code} "
                                              f"failed={rec.failed} errors={rec.errors}"))
                    elif rec.collected <= 0:
                        findings.append(("I", f"receipt for {key} collected 0 tests"))
                    elif commit_ok and rec.commit_sha != evidence["commit_sha"]:
                        findings.append(("I", f"receipt commit {str(rec.commit_sha)[:12]} != bound commit "
                                              f"{evidence['commit_sha'][:12]}"))
                    elif not commit_ok:
                        findings.append(("I", "receipt not bindable: commit unbound"))
                    else:
                        receipt_ok = True

    # ---- binding
    bound = (source_ok and receipt_ok and commit_ok and is_hex64(evidence["source_sha256"])
             and is_hex64(evidence["test_file_sha256"]) and is_hex64(evidence["receipt_sha256"])
             and evidence["source_git_state"] == "clean")
    if bound:
        out["evidence_sha256"] = sha256_canonical({
            "schema": EVIDENCE_SCHEMA,
            "node_id": spec["node_id"],
            "layer": spec["layer"],
            "source_path": _norm_rel(src_rel),
            "symbol": symbol,
            "test_path": _norm_rel(test_rel),
            "source_sha256": evidence["source_sha256"],
            "test_file_sha256": evidence["test_file_sha256"],
            "receipt_sha256": evidence["receipt_sha256"],
            "commit_sha": evidence["commit_sha"],
            "source_git_state": evidence["source_git_state"],
        })
    if not findings and not is_hex64(out["evidence_sha256"]):
        findings.append(("I", "evidence binding incomplete"))

    status = "V"
    for code, _reason in findings:
        if _SEVERITY[code] > _SEVERITY[status]:
            status = code
    out["status"] = status
    out["status_reasons"] = [reason for _code, reason in findings]
    return out


def resolve_all(specs: Iterable[Mapping[str, Any]], repo_root: Any, commit_sha: Optional[str] = None,
                receipts: Optional[Mapping[str, Any]] = None,
                git_runner: Optional[Runner] = None) -> List[Dict[str, Any]]:
    """Resolve every spec; commit_sha=None asks git for HEAD via git_runner."""
    if commit_sha is None:
        commit_sha = git_commit_sha(repo_root, runner=git_runner)
    cache: Dict[Tuple[str, str], str] = {}
    return [resolve_node(s, repo_root, commit_sha, receipts or {}, git_runner=git_runner, _git_cache=cache)
            for s in specs]


def status_counts(resolved: Iterable[Mapping[str, Any]]) -> Dict[str, int]:
    """Count per status code; all five codes present, zero-filled. Unrecognised codes count as U."""
    counts = {code: 0 for code in STATUS_CODES}
    for node in resolved:
        code = node.get("status") if isinstance(node, Mapping) else None
        counts[code if code in counts else "U"] += 1
    return counts


# --------------------------------------------------------------------------------------------
# Trust boundaries, claims register, layer nodes
# --------------------------------------------------------------------------------------------

# (id, from, to, gate_source, gate_symbol, gate_kind, gate_test_path, description)
_BOUNDARIES: Tuple[Tuple[str, str, str, str, str, str, str, str], ...] = (
    ("TB.L0_L1", "L0", "L1", "intent_router.py", "assess", "callable", "tests/test_intent_risk.py",
     "raw intake crosses into routing only through the deterministic risk-tier rules"),
    ("TB.L4_L5", "L4", "L5", "payload_gate.py", "check_payload", "callable",
     "tests/test_production_synth_and_r0_r4.py",
     "an unpromoted proposal reaches verification only after the placeholder / stub gate"),
    ("TB.L4_L7", "L4", "L7", "osiris_cli/living.py", "SPEAK_BPB", "constant", "tests/test_promotion_gate.py",
     "the core's own voice is promoted only at or below SPEAK_BPB bits/byte on held-out exchanges"),
    ("TB.L7_L8", "L7", "L8", "genome_ledger.py", "GenomeLedger", "callable",
     "tests/test_genome_ledger_locks.py",
     "a promotion decision is recorded only through the append-only genome ledger"),
)


def trust_boundaries(repo_root: Any) -> List[Dict[str, Any]]:
    """Trust-zone crossings with their gate located by AST in the real source (read-only)."""
    out: List[Dict[str, Any]] = []
    for bid, frm, to, src, sym, kind, test_rel, desc in _BOUNDARIES:
        path = safe_repo_path(repo_root, src)
        defined, line, value = False, None, None
        src_sha = None
        if path is not None and path.is_file():
            defined, line, value = _symbol_line_and_value(path, sym, want_value=(kind == "constant"))
            src_sha = sha256_file(path)
        entry: Dict[str, Any] = {
            "id": bid,
            "from_layer": frm,
            "to_layer": to,
            "from_zone": TRUST_ZONES[frm],
            "to_zone": TRUST_ZONES[to],
            "gate_source": src,
            "gate_symbol": sym,
            "gate_kind": kind,
            "gate_value": value,
            "gate_line": line,
            "gate_defined": defined,
            "gate_source_sha256": src_sha,
            "gate_test_path": test_rel,
            "description": desc,
        }
        if bid == "TB.L4_L7" and path is not None and path.is_file():
            params: Dict[str, Any] = {}
            for name in ("GATE_WINDOW", "HELDOUT_EVERY"):
                _d, _l, v = _symbol_line_and_value(path, name, want_value=True)
                params[name] = v
            entry["gate_params"] = params
        out.append(entry)
    return out


def claims_register_count() -> int:
    """len(osiris_cli.claims.REGISTER), queried live. claims.py imports only the stdlib and
    physics_checks (stdlib-only) and defines constants, so importing it has no side effects."""
    from .. import claims
    return len(claims.REGISTER)


# layer -> (node suffix, title, source_path, symbol, test_path, extras)
_ANCHORS: Dict[str, Tuple[Tuple[str, str, str, str, str, Dict[str, Any]], ...]] = {
    "L0": (
        ("keys_typed", "a paste is one message, however the terminal splits it",
         "osiris_cli/living.py", "keys_typed", "tests/test_living.py", {}),
        ("typeahead", "keys typed while a command prints are held, not echoed",
         "osiris_cli/living.py", "TypeAhead", "tests/test_typeahead_capture.py", {}),
        ("paste_learning", "governed intake: pasted text is screened before any learning",
         "osiris_cli/paste_learning.py", "assess_security", "tests/test_paste_learning.py", {}),
        ("task_context", "a run ID per task with permissions and budget, recorded before it starts",
         "osiris_cli/task_context.py", "new_context", "tests/test_task_context.py", {}),
    ),
    "L1": (
        ("intent_classify", "intent classifier: code rules, no model",
         "intent_router.py", "classify", "tests/test_intent_risk.py", {}),
        ("risk_assess", "risk tier per request: code rules, no model",
         "intent_router.py", "assess", "tests/test_intent_risk.py", {}),
    ),
    "L2": (
        ("budget_meter", "per-task budgets end runs STOPPED_BUDGET at a cap",
         "osiris_cli/task_context.py", "BudgetMeter", "tests/test_task_budgets.py", {}),
        ("sprint_backlog", "sprint backlog stories",
         "sprint_manager.py", "add_story", "tests/test_task_budgets.py", {}),
    ),
    "L3": (
        ("claims_register", "claims register: verdicts answered by code before any model",
         "osiris_cli/claims.py", "REGISTER", "tests/test_claims.py", {"claims_registered": None}),
        ("claims_match", "a registered claim in a message is matched by code",
         "osiris_cli/claims.py", "match", "tests/test_claims.py", {}),
        ("contracts_load", "canonical contract schemas loaded from contracts/*_v1.json",
         "osiris_cli/contracts_validator.py", "load_contract", "tests/test_contracts_and_s26_cartographer.py",
         {"exercised_via": "validate_contract"}),
        ("contracts_files", "registry of canonical contract files",
         "osiris_cli/contracts_validator.py", "CONTRACT_FILES", "tests/test_contracts_and_s26_cartographer.py",
         {"exercised_via": "validate_contract"}),
        ("contracts_auth_extract", "credential header extraction (X-OSIRIS-Token / X-Session-Token / Bearer)",
         "osiris_cli/contracts_validator.py", "extract_auth_token", "",
         {"note": "no test file in tests/ references this symbol"}),
        ("contracts_auth_verify", "constant-time verification of the recognised auth headers",
         "osiris_cli/contracts_validator.py", "verify_auth_headers", "",
         {"note": "no test file in tests/ references this symbol"}),
        ("contracts_validate", "fail-closed payload validation against the canonical contracts",
         "osiris_cli/contracts_validator.py", "validate_contract", "tests/test_contracts_and_s26_cartographer.py",
         {}),
        ("knowledge", "notes from your docs, cited by file",
         "osiris_cli/knowledge.py", "Knowledge", "tests/test_knowledge_notes.py", {}),
    ),
    "L4": (
        ("code_agent", "tool loop: confined reads, writes proposed for /apply",
         "osiris_cli/code_agent.py", "CodeAgent", "tests/test_code_agent.py", {}),
        ("mentor", "mentor voice (unpromoted assistant)",
         "osiris_cli/living.py", "OllamaMentor", "tests/test_living.py", {}),
        ("evidence_router", "evidence-weighted role & cross-family critic model router",
         "osiris_cli/evidence_router.py", "rank_models", "tests/test_routing_and_codebase_visibility.py", {}),
    ),
    "L5": (
        ("payload_gate", "placeholder gate rejects stub code",
         "payload_gate.py", "check_payload", "tests/test_production_synth_and_r0_r4.py", {}),
        ("ast_firewall", "deny-by-default AST firewall for every verifier",
         "osiris_cli/orchestration/ast_firewall.py", "scan", "tests/test_wave1_gates.py", {}),
        ("probes_safe_path", "read-only probes confine paths",
         "osiris_cli/probes.py", "safe_path", "tests/test_probes.py", {}),
    ),
    "L6": (
        ("bench_ledger", "bench ledger with hashed artifacts",
         "protege.py", "load_ledger", "tests/test_audit_remediation.py", {}),
        ("prepost_split", "paired pre/post scoring on held-out exchanges",
         "osiris_cli/prepost.py", "split", "tests/test_prepost.py", {}),
    ),
    "L7": (
        ("speaking_gate", "speaking gate: the core answers only after earning it on held-out text",
         "osiris_cli/living.py", "Osiris.gate", "tests/test_living.py",
         {"gate_symbol": "SPEAK_BPB", "gate_value": None}),
        ("speak_bpb", "SPEAK_BPB: the bits/byte threshold of the speaking gate",
         "osiris_cli/living.py", "SPEAK_BPB", "tests/test_promotion_gate.py", {}),
        ("quarantine", "a quarantine queue for inconclusive candidates",
         "osiris_cli/quarantine.py", "QuarantineQueue", "tests/test_wave2_capabilities.py", {}),
    ),
    "L8": (
        ("genome_ledger", "genome ledger: dnalang hash chain",
         "genome_ledger.py", "GenomeLedger", "tests/test_genome_ledger_locks.py", {}),
        ("genome_ledger_verify", "genome ledger hash-chain verification",
         "genome_ledger.py", "GenomeLedger.verify", "tests/test_genome_ledger_supersession.py", {}),
        ("run_record_resolve", "write-once run records, resolved by id",
         "run_record.py", "resolve", "tests/test_run_record_resolve.py", {}),
    ),
}


def layer_nodes(repo_root: Any) -> List[Dict[str, Any]]:
    """Anchored NodeSpecs for every layer of `_core.LAYERS`, in layer order.

    Each carries layer_name, built_count (len of the layer's `built` items in _core),
    trust_zone. Dynamic extras: claims_registered (live len(claims.REGISTER)) and the L7 gate
    value (SPEAK_BPB read by AST from repo_root/osiris_cli/living.py). A layer with no anchor
    entry gets one node with empty source/test so it resolves to U rather than vanishing."""
    from ._core import LAYERS

    speak = None
    living = safe_repo_path(repo_root, "osiris_cli/living.py")
    if living is not None and living.is_file():
        _d, _l, speak = _symbol_line_and_value(living, "SPEAK_BPB", want_value=True)

    nodes: List[Dict[str, Any]] = []
    for layer in LAYERS:
        common = {
            "layer_name": layer.name,
            "built_count": len(layer.built),
            "trust_zone": TRUST_ZONES.get(layer.key, f"{layer.key} {layer.name}"),
        }
        anchors = _ANCHORS.get(layer.key, ())
        if not anchors:
            nodes.append(node_spec(f"{layer.key}.unanchored", layer.key, f"{layer.name}: no anchor declared",
                                   **common))
            continue
        for suffix, title, src, sym, test, extras in anchors:
            extra = dict(common)
            extra.update(extras)
            if "claims_registered" in extra:
                extra["claims_registered"] = claims_register_count()
            if extra.get("gate_symbol") == "SPEAK_BPB":
                extra["gate_value"] = speak
            nodes.append(node_spec(f"{layer.key}.{suffix}", layer.key, title, src, sym, test, **extra))
    return nodes


__all__ = [
    "CONTROL_WORDING",
    "STATUS_LEGEND",
    "TRUST_ZONES",
    "RECEIPTS_SCHEMA",
    "EVIDENCE_SCHEMA",
    "GIT_STATES",
    "TestReceipt",
    "trust_boundaries",
    "claims_register_count",
    "layer_nodes",
    "symbol_defined",
    "safe_repo_path",
    "is_secret_name",
    "git_commit_sha",
    "git_path_state",
    "parse_junit_counts",
    "run_test_receipts",
    "write_receipts",
    "load_receipts",
    "load_receipts_report",
    "resolve_node",
    "resolve_all",
    "status_counts",
]
