"""Read-only source provenance and recovery bundles for both substrates.

The module never writes to the repository, never runs checkout/reset/clean and never reads a
file that matches the secret denylist. It records Git identities, executable-source SHA-256
digests, import resolution and substrate configuration, then compares two manifests. A
recovery bundle contains tracked diffs and untracked source files only, plus restoration
instructions, and is written with mode 0600.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

SCHEMA = "osiris.source-provenance/v1"
COMPARE_SCHEMA = "osiris.source-provenance-compare/v1"
SOURCE_SUFFIXES = (".py", ".sh", ".bash", ".toml", ".dna")
RUNTIME_PREFIXES = ("osiris_cli/",)
SECRET_NAMES = re.compile(
    r"(^|/)(\.env(\..*)?|apikey.*\.json|.*credential(s)?.*\.(json|ya?ml|toml|txt)|"
    r".*secret(s)?.*\.(json|ya?ml|toml|txt)|.*token(s)?.*\.(json|ya?ml|txt)|"
    r"id_rsa.*|id_ed25519.*|.*\.pem|.*\.key|\.netrc|\.bash_history)$",
    re.IGNORECASE,
)
_EXCLUDED_DIRS = {".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
                  "node_modules", ".venv", "venv", "artifacts", "dist", "build"}


class ProvenanceError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _run(root: Path, args: Sequence[str], *, binary: bool = False,
         check: bool = True) -> Tuple[int, Any]:
    proc = subprocess.run(list(args), cwd=str(root), capture_output=True, text=not binary,
                          timeout=120)
    if check and proc.returncode != 0:
        raise ProvenanceError("GIT_FAILED", f"{' '.join(args)}: {str(proc.stderr).strip()[:200]}")
    return proc.returncode, proc.stdout


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_secret(relative: str) -> bool:
    return bool(SECRET_NAMES.search(relative.replace("\\", "/")))


def _is_source(relative: str) -> bool:
    return relative.endswith(SOURCE_SUFFIXES) and not _is_secret(relative)


def _walk_source(root: Path) -> Iterable[Path]:
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _EXCLUDED_DIRS and not d.startswith("."))
        for name in sorted(filenames):
            path = Path(dirpath) / name
            relative = path.relative_to(root).as_posix()
            if _is_source(relative):
                yield path


def _git(root: Path, *args: str) -> str:
    return _run(root, ("git",) + args)[1].strip()


def _status_rows(root: Path) -> List[Dict[str, str]]:
    raw = _run(root, ("git", "status", "--porcelain=v1", "-z"), binary=True)[1]
    rows: List[Dict[str, str]] = []
    for entry in raw.split(b"\0"):
        if not entry:
            continue
        text = entry.decode("utf-8", "replace")
        if len(text) < 4:
            continue
        rows.append({"status": text[:2], "path": text[3:]})
    return rows


def _diff_sha256(root: Path, *, cached: bool, paths: Sequence[str]) -> str:
    if not paths:
        return _sha256_bytes(b"")
    args = ["git", "diff", "--binary"]
    if cached:
        args.append("--cached")
    args.extend(["--", *paths])
    return _sha256_bytes(_run(root, args, binary=True)[1])


def _source_manifest(root: Path, paths: Iterable[Path]) -> Dict[str, Any]:
    files = []
    for path in sorted(set(paths)):
        relative = path.relative_to(root).as_posix()
        if not path.is_file() or _is_secret(relative):
            continue
        files.append({"path": relative, "bytes": path.stat().st_size,
                      "sha256": _sha256_file(path)})
    canonical = json.dumps(files, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return {"count": len(files), "manifest_sha256": _sha256_bytes(canonical.encode("utf-8")),
            "files": files}


def _import_origin(module: str) -> Dict[str, str]:
    import importlib.util

    try:
        spec = importlib.util.find_spec(module)
    except (ImportError, ValueError, AttributeError):
        return {"module": module, "origin": "", "error": "not importable"}
    if spec is None:
        return {"module": module, "origin": "", "error": "not found"}
    origin = spec.origin or ""
    if not origin or origin == "namespace":
        locations = list(spec.submodule_search_locations or [])
        origin = locations[0] if locations else ""
    return {"module": module, "origin": origin}


def _config_names() -> List[str]:
    allowed = ("OSIRIS_HOME", "TERMUX_VERSION", "VIRTUAL_ENV", "PYTHONPATH", "PATH",
               "OLLAMA_HOST", "XDG_RUNTIME_DIR")
    names = [name for name in allowed if os.environ.get(name)]
    names.extend(sorted(name for name in os.environ if name.startswith("OSIRIS_") and name not in names))
    return sorted(set(names))


def manifest(root: Path | str, *, node: str) -> Dict[str, Any]:
    base = Path(root).expanduser().resolve()
    if not (base / ".git").exists():
        raise ProvenanceError("NOT_A_GIT_REPO", f"{base} has no .git directory")
    status = [row for row in _status_rows(base) if not _is_secret(row["path"])]
    tracked_paths = [base / row["path"] for row in status if "?" not in row["status"]]
    untracked_paths = [base / row["path"] for row in status if row["status"] == "??"]
    all_source = list(_walk_source(base))
    runtime_paths = [p for p in all_source
                     if p.relative_to(base).as_posix().startswith(RUNTIME_PREFIXES)]
    changed_source = [p for p in tracked_paths + untracked_paths if _is_source(str(p))]
    allowed_changed = [p.relative_to(base).as_posix() for p in changed_source
                       if p.is_file() and not _is_secret(p.relative_to(base).as_posix())]

    head = _git(base, "rev-parse", "HEAD")
    tracked_files = _git(base, "ls-files").splitlines()
    return {
        "schema": SCHEMA,
        "node": node,
        "root": str(base),
        "observed_epoch_s": int(time.time()),
        "git": {
            "head": head,
            "branch": _git(base, "rev-parse", "--abbrev-ref", "HEAD"),
            "head_tree": _git(base, "rev-parse", "HEAD^{tree}"),
            "tracked_count": len(tracked_files),
            "status_sha256": _sha256_bytes(json.dumps(status, sort_keys=True).encode("utf-8")),
            "status": status,
        },
        "source": _source_manifest(base, all_source),
        "runtime_source": _source_manifest(base, runtime_paths),
        "changed_source": _source_manifest(base, changed_source),
        "diff": {"worktree_sha256": _diff_sha256(base, cached=False, paths=allowed_changed),
                 "index_sha256": _diff_sha256(base, cached=True, paths=allowed_changed),
                 "paths": allowed_changed},
        "imports": [_import_origin(name) for name in ("osiris_cli", "dnalang", "organism_sim", "qiskit")],
        "runtime": {
            "executable": sys.executable,
            "prefix": sys.prefix,
            "python": platform.python_version(),
            "platform": platform.platform(),
            "machine": platform.machine(),
            "cpu_count": os.cpu_count() or 0,
            "sys_path_sha256": _sha256_bytes(json.dumps(sys.path, sort_keys=True).encode("utf-8")),
            "cwd": os.getcwd(),
        },
        "config": {"env_names": _config_names()},
        "secret_policy": "no .env*, key, token, credential or signing file was read or bundled",
    }


def compare(left: Mapping[str, Any], right: Mapping[str, Any]) -> Dict[str, Any]:
    if left.get("schema") != SCHEMA or right.get("schema") != SCHEMA:
        raise ProvenanceError("BAD_MANIFEST", "both inputs must be source-provenance/v1")
    left_files = {row["path"]: row for row in left.get("runtime_source", {}).get("files", [])}
    right_files = {row["path"]: row for row in right.get("runtime_source", {}).get("files", [])}
    only_left = sorted(set(left_files) - set(right_files))
    only_right = sorted(set(right_files) - set(left_files))
    different = [{"path": path, "left_sha256": left_files[path]["sha256"],
                  "right_sha256": right_files[path]["sha256"]}
                 for path in sorted(set(left_files) & set(right_files))
                 if left_files[path]["sha256"] != right_files[path]["sha256"]]
    return {
        "schema": COMPARE_SCHEMA,
        "left": {"node": left.get("node"), "head": left.get("git", {}).get("head"),
                 "runtime_manifest_sha256": left.get("runtime_source", {}).get("manifest_sha256")},
        "right": {"node": right.get("node"), "head": right.get("git", {}).get("head"),
                  "runtime_manifest_sha256": right.get("runtime_source", {}).get("manifest_sha256")},
        "equal": not only_left and not only_right and not different,
        "equal_count": len(set(left_files) & set(right_files)) - len(different),
        "only_left": only_left,
        "only_right": only_right,
        "different": different,
        "generated_epoch_s": int(time.time()),
    }


def recovery_bundle(manifest_data: Mapping[str, Any], out: Path | str) -> Path:
    """Bundle tracked diffs and untracked source files; never include a secret path."""
    if manifest_data.get("schema") != SCHEMA:
        raise ProvenanceError("BAD_MANIFEST", f"expected {SCHEMA}")
    root = Path(str(manifest_data["root"])).resolve()
    target = Path(out).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    status = manifest_data.get("git", {}).get("status", [])
    changed = [row["path"] for row in status
               if row["status"] != "??" and not _is_secret(row["path"])]
    untracked = [row["path"] for row in status
                 if row["status"] == "??" and _is_source(row["path"])]
    with tempfile.TemporaryDirectory(prefix="osiris-recovery-") as staging:
        stage = Path(staging)
        if changed:
            diff = _run(root, ["git", "diff", "--binary", "--", *changed], binary=True)[1]
            (stage / "tracked.patch").write_bytes(diff)
        staged_untracked = []
        for relative in untracked:
            source = root / relative
            if not source.is_file() or _is_secret(relative):
                continue
            destination = stage / "untracked" / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(source.read_bytes())
            staged_untracked.append(relative)
        instructions = {
            "schema": "osiris.recovery-bundle/v1",
            "node": manifest_data.get("node"),
            "head": manifest_data.get("git", {}).get("head"),
            "tracked_patch": "tracked.patch" if changed else "",
            "untracked": staged_untracked,
            "restore": [
                "verify the bundle SHA-256 against the handover record",
                "apply tracked.patch with `git apply --check` before `git apply`",
                "copy untracked files only after confirming they are absent or identical",
                "never apply this bundle over a different HEAD without an operator review",
            ],
        }
        (stage / "RESTORE.json").write_text(json.dumps(instructions, indent=2, sort_keys=True) + "\n",
                                            encoding="utf-8")
        (stage / "manifest.json").write_text(
            json.dumps(manifest_data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        with tarfile.open(target, "w:gz") as archive:
            for path in sorted(stage.rglob("*")):
                archive.add(path, arcname=path.relative_to(stage).as_posix())
    os.chmod(target, 0o600)
    return target


def main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="python -m osiris_cli.source_provenance")
    parser.add_argument("--root", required=True)
    parser.add_argument("--node", choices=("node-alpha", "node-beta"), required=True)
    parser.add_argument("--out", default="")
    parser.add_argument("--bundle", default="")
    parser.add_argument("--compare", nargs=2, metavar=("LEFT", "RIGHT"), default=None)
    parser.add_argument("--compare-out", default="")
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.compare:
        left = json.loads(Path(args.compare[0]).read_text(encoding="utf-8"))
        right = json.loads(Path(args.compare[1]).read_text(encoding="utf-8"))
        result = compare(left, right)
        text = json.dumps(result, indent=2, sort_keys=True) + "\n"
        if args.compare_out:
            Path(args.compare_out).write_text(text, encoding="utf-8")
        print(text)
        return 0 if result["equal"] else 1
    data = manifest(args.root, node=args.node)
    text = json.dumps(data, indent=2, sort_keys=True) + "\n"
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    if args.bundle:
        recovery_bundle(data, args.bundle)
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
