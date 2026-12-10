"""Deterministic quality screen for a /code write proposal, run before a candidate is shown (P0-03).

Why it exists: the /code write path showed candidates for /apply after checking only that
the target path was confined. The placeholder gate (``payload_gate``) guarded Engine 2 and the
synthesis paths, not this one. One observed candidate replaced a 230-line symbolic invariance
audit with 43 lines of empty classes, ``pass`` bodies and placeholder comments, and the
operator was offered it for /apply.

A candidate is screened before the REPL sees it and screened again when it is applied. The
screens, all static (nothing is imported or run):

- UNSEEN_DELETION / SOURCE_CHANGED_SINCE_READ: a candidate may not delete lines the agent
  never read in this run (``UNSEEN_DELETION_LINES`` or more non-blank lines), and if the agent
  read the file, the bytes on disk must still be the bytes it
  read. write_patch is exempt: its SHA-256 precondition is the same check. Every candidate is
  also bound to the digest of the bytes its diff was computed against (``before_sha256``), and
  an apply refuses once they change.
- EMPTIED_FILE: non-empty content replaced by nothing.
- PLACEHOLDER_TEXT: an added line carries a placeholder or omission marker.
- SYNTAX_ERROR (Python): the candidate does not parse.
- STUB_FUNCTION / EMPTY_CLASS (Python): a function that is new, or was implemented before,
  whose body is only ``pass``, ``...``, ``raise NotImplementedError`` or ``return None``; a
  class with no body that has no base class or had a body before.
- API_REMOVED / API_SIGNATURE_CHANGED (Python): a public module-level name or public method
  disappears, a parameter of a public function disappears, or a required one is added.
- DESTRUCTIVE_REPLACEMENT (Python): definitions disappear while the code shrinks by at least
  half (``SHRINK_LIMIT``).
- TEST_WITHOUT_ASSERTION (Python tests): a new or changed test function that cannot fail.

Passing says only that none of these shapes was found. AST validity is not semantic
correctness: the change is unverified until its tests run, and it is written only after the
operator types /apply. The verdict, bound to the candidate's SHA-256, is recorded with the
proposal.
"""
from __future__ import annotations

import ast
import difflib
import hashlib
import io
import os
import re
import tokenize
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import payload_gate

SHRINK_LIMIT = 0.5
UNSEEN_DELETION_LINES = 5

#: Omission and placeholder phrases models leave in place of code, on top of payload_gate's.
_OMISSION_RE = re.compile(
    r"rest of (?:the )?(?:code|implementation|file|module|function|class)|"
    r"(?:existing|original|previous) (?:code|implementation|logic|functions?|methods?)"
    r" (?:goes |remains?|is |here|unchanged|omitted)|"
    r"\bremains? unchanged\b|omitted for brevity|for brevity|"
    r"(?:implementation|logic|code) goes here|add (?:your |the )?(?:logic|implementation|code) here|"
    r"\bsimplified (?:version|implementation)\b|"
    r"#\s*\.\.\.\s*$",
    re.IGNORECASE,
)

_PY_SUFFIXES = (".py", ".pyi")


@dataclass(frozen=True)
class Finding:
    code: str
    detail: str


@dataclass(frozen=True)
class Verdict:
    ok: bool
    path: str
    before_sha256: Optional[str]
    after_sha256: str
    findings: Tuple[Finding, ...]
    risk: Dict[str, Any]

    def summary(self) -> str:
        if self.ok:
            return "passed the static proposal screens (not a semantic check)"
        return "; ".join(f"{f.code}: {f.detail}" for f in self.findings)

    def record(self) -> Dict[str, Any]:
        return {"ok": self.ok, "path": self.path, "before_sha256": self.before_sha256,
                "after_sha256": self.after_sha256,
                "findings": [{"code": f.code, "detail": f.detail} for f in self.findings],
                "risk": dict(self.risk), "semantic_check": False}


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _added_lines(before: str, after: str) -> List[str]:
    a, b = before.splitlines(), after.splitlines()
    out: List[str] = []
    for tag, _i1, _i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag in ("insert", "replace"):
            out.extend(b[j1:j2])
    return out


def _removed_lines(before: str, after: str) -> int:
    a, b = before.splitlines(), after.splitlines()
    n = 0
    for tag, i1, i2, _j1, _j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag in ("delete", "replace"):
            n += sum(1 for line in a[i1:i2] if line.strip())
    return n


def _code_lines(text: str, python: bool) -> int:
    """Non-blank lines that are not comments or docstrings (Python) / non-blank lines (other)."""
    if not python:
        return sum(1 for line in text.splitlines() if line.strip())
    lines = set()
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type in (tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT,
                            tokenize.DEDENT, tokenize.ENDMARKER, tokenize.ENCODING):
                continue
            if tok.type == tokenize.STRING and tok.line.strip() == tok.string.strip():
                continue  # a string standing alone on its line: docstring or comment block
            lines.update(range(tok.start[0], tok.end[0] + 1))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return sum(1 for line in text.splitlines() if line.strip() and not line.strip().startswith("#"))
    return len(lines)


def _definitions(tree: ast.Module) -> Dict[str, ast.AST]:
    """Qualified name -> node for module-level functions/classes and their methods/nested classes."""
    out: Dict[str, ast.AST] = {}

    def walk(body: List[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = prefix + node.name
                out[name] = node
                if isinstance(node, ast.ClassDef):
                    walk(node.body, name + ".")

    walk(tree.body, "")
    return out


def _public_module_names(tree: ast.Module) -> List[str]:
    names: List[str] = []
    explicit: Optional[List[str]] = None
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.append(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for t in targets:
                if isinstance(t, ast.Name):
                    if t.id == "__all__" and isinstance(node.value, (ast.List, ast.Tuple)):
                        explicit = [e.value for e in node.value.elts
                                    if isinstance(e, ast.Constant) and isinstance(e.value, str)]
                    names.append(t.id)
    public = [n for n in names if not n.startswith("_")]
    return sorted(set(public) | set(explicit or []))


def _is_empty_class(node: ast.ClassDef) -> bool:
    stmts = [s for s in node.body if not payload_gate._is_docstring(s)]
    return all(isinstance(s, ast.Pass) or (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)
                                           and s.value.value is Ellipsis) for s in stmts)


def _base_names(node: ast.ClassDef) -> List[str]:
    out = []
    for b in node.bases:
        if isinstance(b, ast.Name):
            out.append(b.id)
        elif isinstance(b, ast.Attribute):
            out.append(b.attr)
        elif isinstance(b, ast.Subscript):
            v = b.value
            out.append(v.id if isinstance(v, ast.Name) else getattr(v, "attr", ""))
    return out


def _params(fn: ast.AST) -> Tuple[List[str], List[str]]:
    """(all parameter names, required parameter names) of a function node."""
    a = fn.args  # type: ignore[attr-defined]
    positional = list(a.posonlyargs) + list(a.args)
    n_pos_defaults = len(a.defaults)
    required = [p.arg for p in positional[:len(positional) - n_pos_defaults]]
    required += [p.arg for p, d in zip(a.kwonlyargs, a.kw_defaults) if d is None]
    names = [p.arg for p in positional + list(a.kwonlyargs)]
    if a.vararg:
        names.append("*" + a.vararg.arg)
    if a.kwarg:
        names.append("**" + a.kwarg.arg)
    return names, required


def _asserts(fn: ast.AST) -> bool:
    for n in ast.walk(fn):
        if isinstance(n, ast.Assert):
            return True
        if isinstance(n, ast.Raise):
            return True
        if isinstance(n, ast.Call):
            f = n.func
            name = f.attr if isinstance(f, ast.Attribute) else (f.id if isinstance(f, ast.Name) else "")
            if name in ("raises", "fail", "warns", "deprecated_call") or name.lstrip("_").startswith(
                    ("assert", "check", "verify", "expect", "ensure", "require")):
                return True
        if isinstance(n, ast.With):
            for item in n.items:
                c = item.context_expr
                if isinstance(c, ast.Call):
                    f = c.func
                    name = f.attr if isinstance(f, ast.Attribute) else (f.id if isinstance(f, ast.Name) else "")
                    if name in ("raises", "warns", "assertRaises", "assertRaisesRegex", "assertWarns"):
                        return True
    return False


def _python_findings(rel_path: str, before: Optional[str], after: str,
                     findings: List[Finding], risk: Dict[str, Any]) -> None:
    try:
        new_tree = ast.parse(after)
    except SyntaxError as exc:
        findings.append(Finding("SYNTAX_ERROR", f"line {exc.lineno}: {exc.msg}"))
        return
    old_tree: Optional[ast.Module] = None
    if before is not None:
        try:
            old_tree = ast.parse(before)
        except SyntaxError:
            old_tree = None  # the file on disk does not parse; nothing to compare against
    new_defs = _definitions(new_tree)
    old_defs = _definitions(old_tree) if old_tree is not None else {}

    def unchanged(name: str) -> bool:
        return name in old_defs and ast.dump(old_defs[name]) == ast.dump(new_defs[name])

    protocol_classes = {name for name, node in new_defs.items()
                        if isinstance(node, ast.ClassDef)
                        and set(_base_names(node)) & {"Protocol", "ABC"}}
    stubs, empties = [], []
    for name, node in new_defs.items():
        if unchanged(name):
            continue
        if isinstance(node, ast.ClassDef):
            if _is_empty_class(node):
                old = old_defs.get(name)
                emptied = isinstance(old, ast.ClassDef) and not _is_empty_class(old)
                if not node.bases or emptied:
                    empties.append(name)
            continue
        if node.name == "__init__" or payload_gate._decorator_names(node) & payload_gate._EXEMPT_DECORATORS:
            continue
        if name.rpartition(".")[0] in protocol_classes:
            continue
        if payload_gate._is_stub_body(node.body):
            old = old_defs.get(name)
            if old is None or not payload_gate._is_stub_body(getattr(old, "body", [])):
                stubs.append(name)
    if stubs:
        findings.append(Finding("STUB_FUNCTION", f"no implementation in {', '.join(stubs[:6])}"
                                + (f" (+{len(stubs) - 6} more)" if len(stubs) > 6 else "")))
    if empties:
        findings.append(Finding("EMPTY_CLASS", f"empty class body: {', '.join(empties[:6])}"))

    base = os.path.basename(rel_path)
    if base.startswith("test_") or base.endswith("_test.py"):
        silent = [name for name, node in new_defs.items()
                  if not isinstance(node, ast.ClassDef) and node.name.startswith("test")
                  and not unchanged(name) and not _asserts(node)]
        if silent:
            findings.append(Finding("TEST_WITHOUT_ASSERTION", f"cannot fail: {', '.join(silent[:6])}"))

    if old_tree is None:
        return
    old_public = _public_module_names(old_tree)
    new_public = set(_public_module_names(new_tree))
    removed_api = [n for n in old_public if n not in new_public]
    for name, node in old_defs.items():
        if "." in name and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            cls, _, meth = name.rpartition(".")
            if (not meth.startswith("_") and not any(p.startswith("_") for p in cls.split("."))
                    and cls in new_defs and name not in new_defs):
                removed_api.append(name)
    if removed_api:
        findings.append(Finding("API_REMOVED", f"public names disappear: {', '.join(removed_api[:8])}"))
    changed_sigs = []
    for name, old in old_defs.items():
        new = new_defs.get(name)
        if (new is None or not isinstance(old, (ast.FunctionDef, ast.AsyncFunctionDef))
                or not isinstance(new, (ast.FunctionDef, ast.AsyncFunctionDef))):
            continue
        if any(part.startswith("_") and not (part.startswith("__") and part.endswith("__"))
               for part in name.split(".")):
            continue
        old_names, _ = _params(old)
        new_names, new_required = _params(new)
        lost = [p for p in old_names if p not in new_names]
        added_required = [p for p in new_required if p not in old_names]
        if lost or added_required:
            what = []
            if lost:
                what.append("drops " + ", ".join(lost))
            if added_required:
                what.append("now requires " + ", ".join(added_required))
            changed_sigs.append(f"{name} ({'; '.join(what)})")
    if changed_sigs:
        findings.append(Finding("API_SIGNATURE_CHANGED", "; ".join(changed_sigs[:5])))

    removed_defs = sorted(n for n in old_defs if n not in new_defs)
    lines_before = risk["code_lines_before"]
    lines_after = risk["code_lines_after"]
    shrink = 0.0 if not lines_before else max(0.0, 1.0 - lines_after / lines_before)
    risk["removed_definitions"] = removed_defs
    risk["shrink"] = round(shrink, 4)
    if removed_defs and shrink >= SHRINK_LIMIT:
        findings.append(Finding(
            "DESTRUCTIVE_REPLACEMENT",
            f"{lines_before} -> {lines_after} code lines ({shrink:.0%} smaller) and "
            f"{len(removed_defs)} definition(s) removed: {', '.join(removed_defs[:8])}"))


def assess(rel_path: str, before: Optional[bytes], after_text: str, *,
           read_sha256: Optional[str] = None, source_verified: bool = False) -> Verdict:
    """Screen the replacement of ``rel_path`` (``before`` = current bytes, None if new).

    ``read_sha256`` is the digest of the file as the agent last read it in this run;
    ``source_verified`` says the caller already bound the change to the current bytes (a
    write_patch SHA-256 precondition).
    """
    findings: List[Finding] = []
    after_bytes = after_text.encode("utf-8")
    before_sha = sha256_hex(before) if before is not None else None
    python = rel_path.endswith(_PY_SUFFIXES)
    before_text = before.decode("utf-8", errors="replace") if before is not None else None
    risk: Dict[str, Any] = {
        "existed": before is not None,
        "code_lines_before": _code_lines(before_text, python) if before_text is not None else 0,
        "code_lines_after": _code_lines(after_text, python),
    }
    if before_text is not None:
        removed = _removed_lines(before_text, after_text)
        risk["removed_lines"] = removed
        if not source_verified:
            if read_sha256 is not None and read_sha256 != before_sha:
                findings.append(Finding("SOURCE_CHANGED_SINCE_READ", "the file on disk is not the "
                                        "version read in this run; read it again"))
            elif read_sha256 is None and removed >= UNSEEN_DELETION_LINES:
                findings.append(Finding("UNSEEN_DELETION", f"the candidate deletes {removed} line(s) "
                                        f"of a file not read in this run; read_file it first, or "
                                        f"use write_patch"))
    if before_text is not None and before_text.strip() and not after_text.strip():
        findings.append(Finding("EMPTIED_FILE", "the candidate deletes all content"))
    added = _added_lines(before_text or "", after_text)
    markers = []
    for line in added:
        m = payload_gate._PLACEHOLDER_MARKERS_RE.search(line) or _OMISSION_RE.search(line)
        if m:
            markers.append(m.group(0).strip())
    if markers:
        findings.append(Finding("PLACEHOLDER_TEXT", "added lines say " + ", ".join(
            repr(m) for m in list(dict.fromkeys(markers))[:4])))
    if python:
        _python_findings(rel_path, before_text, after_text, findings, risk)
    return Verdict(ok=not findings, path=rel_path, before_sha256=before_sha,
                   after_sha256=sha256_hex(after_bytes), findings=tuple(findings), risk=risk)
