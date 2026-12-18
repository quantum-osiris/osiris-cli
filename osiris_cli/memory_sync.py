"""Deterministic memory snapshots, conflict-aware comparison, transactional import and
authenticated encrypted backups.

Hash-chained ledgers cannot be concatenated from two nodes without breaking their links.
This module therefore never auto-merges a divergent ledger: it hashes each known ledger,
classifies it as equal / left-only / right-only / diverged, and returns a plan for the
operator. Copying a missing file is a separate, explicit action.

No model context, credential value or secret file is read. Archive audits read member
names only and never extract content.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import tarfile
import time
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

SCHEMA = "osiris.memory-sync/v1"
PLAN_SCHEMA = "osiris.memory-sync-plan/v1"
TRANSFER_SCHEMA = "osiris.memory-transfer-plan/v1"
BACKUP_MAGIC = b"OSIRISMEM1"
BACKUP_SCHEMA = "osiris.memory-backup/v1"
LEDGERS = (
    "living/exchanges.jsonl",
    "tasks/task_runs.jsonl",
    "task_receipts.jsonl",
    "genome_ledger.jsonl",
    "bench/results.ledger.jsonl",
    "receipts/vertical_slice.jsonl",
    "authorization_ledger.jsonl",
    "code/receipts.jsonl",
    "code/runs/",
)
# An entry ending in "/" names a directory of per-record JSON files (one run per file, as
# ``osiris_cli.code_runs`` writes them). ``snapshot`` lists each top-level ``*.json`` in it as
# its own shard, so two devices are compared run by run and a run that advanced on both is a
# per-run conflict. Lock, cancel and temp files and subdirectories are never listed.
_SECRET_PATTERNS = re.compile(
    r"(^|/)(\.env(\..*)?|apikey.*\.json|.*credential(s)?.*\.(json|ya?ml|toml|txt)|"
    r".*secret(s)?.*\.(json|ya?ml|toml|txt)|.*token(s)?.*\.(json|ya?ml|txt)|"
    r"id_rsa.*|id_ed25519.*|.*\.pem|.*\.key|\.netrc|\.bash_history)$",
    re.IGNORECASE,
)


class MemorySyncError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def is_secret_path(relative: str) -> bool:
    return bool(_SECRET_PATTERNS.search(str(relative).replace("\\", "/")))


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class Shard:
    relative_path: str
    exists: bool
    bytes: int
    lines: int
    sha256: str
    head_sha256: str
    tail_sha256: str

    def to_dict(self) -> Dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self)}


def _expand_ledgers(base: Path, ledgers: Sequence[str]) -> List[str]:
    out: List[str] = []
    for rel in ledgers:
        if not rel.endswith("/"):
            out.append(rel)
            continue
        directory = base / rel
        if directory.is_symlink() or not directory.is_dir():
            continue
        for child in sorted(directory.iterdir()):
            if child.name.startswith(".") or child.suffix != ".json":
                continue
            if child.is_symlink() or not child.is_file() or is_secret_path(rel + child.name):
                continue
            out.append(rel + child.name)
    return out


def snapshot(root: Path | str, *, ledgers: Sequence[str] = LEDGERS) -> Dict[str, Any]:
    base = Path(root).expanduser().resolve()
    shards: List[Shard] = []
    for rel in ledgers:
        if is_secret_path(rel):
            raise MemorySyncError("SECRET_PATH", f"refusing to snapshot {rel!r}")
    for rel in _expand_ledgers(base, ledgers):
        if is_secret_path(rel):
            raise MemorySyncError("SECRET_PATH", f"refusing to snapshot {rel!r}")
        path = base / rel
        if not path.is_file():
            shards.append(Shard(rel, False, 0, 0, "", "", ""))
            continue
        data = path.read_bytes()
        lines = data.count(b"\n")
        first = data.split(b"\n", 1)[0] if data else b""
        last = data.rstrip(b"\n").rsplit(b"\n", 1)[-1] if data else b""
        shards.append(Shard(
            relative_path=rel, exists=True, bytes=len(data), lines=lines,
            sha256=hashlib.sha256(data).hexdigest(),
            head_sha256=hashlib.sha256(first).hexdigest() if first else "",
            tail_sha256=hashlib.sha256(last).hexdigest() if last else "",
        ))
    body = [shard.to_dict() for shard in shards]
    manifest_sha = _sha256_bytes(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    return {
        "schema": SCHEMA,
        "root": str(base),
        "observed_epoch_s": int(time.time()),
        "manifest_sha256": manifest_sha,
        "shards": body,
    }


def compare(left: Mapping[str, Any], right: Mapping[str, Any]) -> Dict[str, Any]:
    if left.get("schema") != SCHEMA or right.get("schema") != SCHEMA:
        raise MemorySyncError("BAD_SNAPSHOT", "both inputs must be osiris.memory-sync/v1")
    left_map = {s["relative_path"]: s for s in left.get("shards", [])}
    right_map = {s["relative_path"]: s for s in right.get("shards", [])}
    results = []
    for rel in sorted(set(left_map) | set(right_map)):
        a, b = left_map.get(rel), right_map.get(rel)
        if a is None:
            status = "RIGHT_ONLY"
        elif b is None:
            status = "LEFT_ONLY"
        elif not a["exists"] and not b["exists"]:
            status = "ABSENT"
        elif a["exists"] and not b["exists"]:
            status = "LEFT_ONLY"
        elif b["exists"] and not a["exists"]:
            status = "RIGHT_ONLY"
        elif a["sha256"] == b["sha256"]:
            status = "EQUAL"
        else:
            status = "DIVERGED"
        results.append({
            "relative_path": rel, "status": status,
            "left_sha256": a["sha256"] if a else "", "right_sha256": b["sha256"] if b else "",
            "left_lines": a["lines"] if a else 0, "right_lines": b["lines"] if b else 0,
        })
    conflicts = [row for row in results if row["status"] == "DIVERGED"]
    return {
        "schema": PLAN_SCHEMA,
        "left_root": left.get("root"), "right_root": right.get("root"),
        "left_manifest_sha256": left.get("manifest_sha256", ""),
        "right_manifest_sha256": right.get("manifest_sha256", ""),
        "generated_epoch_s": int(time.time()),
        "results": results,
        "conflicts": conflicts,
        "auto_merge": False,
        "action": "operator review required" if conflicts else "no divergent ledger",
    }


def plan_transfer(source: Mapping[str, Any], target: Mapping[str, Any]) -> Dict[str, Any]:
    """Plan a one-way copy. Divergent shards are conflicts, never overwritten."""
    plan = compare(source, target)
    actions = []
    for row in plan["results"]:
        if row["status"] == "RIGHT_ONLY":
            action = "KEEP_TARGET"
        elif row["status"] == "LEFT_ONLY":
            action = "COPY"
        elif row["status"] == "EQUAL":
            action = "SKIP"
        elif row["status"] == "DIVERGED":
            action = "CONFLICT"
        else:
            action = "ABSENT"
        actions.append(dict(row, action=action))
    return {
        "schema": TRANSFER_SCHEMA,
        "source_root": plan["left_root"], "target_root": plan["right_root"],
        "source_manifest_sha256": plan["left_manifest_sha256"],
        "target_manifest_sha256": plan["right_manifest_sha256"],
        "generated_epoch_s": int(time.time()),
        "actions": actions,
        "auto_merge": False,
        "conflicts": [row for row in actions if row["action"] == "CONFLICT"],
    }


def import_shard(source_root: Path | str, target_root: Path | str, relative_path: str,
                 expected_sha256: str) -> Dict[str, Any]:
    """Transactionally copy one missing shard. Never overwrites an existing file."""
    if is_secret_path(relative_path):
        raise MemorySyncError("SECRET_PATH", f"refusing to import {relative_path!r}")
    if not re.fullmatch(r"[0-9a-f]{64}", expected_sha256 or ""):
        raise MemorySyncError("BAD_DIGEST", "expected_sha256 must be 64 lowercase hex")
    source = (Path(source_root).expanduser().resolve() / relative_path)
    target = (Path(target_root).expanduser().resolve() / relative_path)
    if not source.is_file():
        raise MemorySyncError("MISSING_SOURCE", f"{relative_path} is not in the source root")
    actual = _sha256_file(source)
    if actual != expected_sha256:
        raise MemorySyncError("SOURCE_DIGEST_MISMATCH", f"{relative_path} changed after the manifest")
    if target.exists():
        if target.is_file() and _sha256_file(target) == expected_sha256:
            return {"relative_path": relative_path, "state": "DUPLICATE", "sha256": expected_sha256}
        raise MemorySyncError("CONFLICT", f"{relative_path} already exists with different content")
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.parent / ("." + target.name + "." + str(os.getpid()) + ".tmp")
    try:
        with source.open("rb") as reader, temp.open("wb") as writer:
            while True:
                chunk = reader.read(65536)
                if not chunk:
                    break
                writer.write(chunk)
            writer.flush()
            os.fsync(writer.fileno())
        os.replace(temp, target)
    finally:
        if temp.exists():
            temp.unlink()
    return {"relative_path": relative_path, "state": "IMPORTED", "sha256": expected_sha256}


def _derive_key(passphrase: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

    return Scrypt(salt=salt, length=32, n=n, r=r, p=p).derive(passphrase.encode("utf-8"))


def encrypted_backup(root: Path | str, relative_paths: Iterable[str], out: Path | str,
                     passphrase: str, *, n: int = 2 ** 14, r: int = 8, p: int = 1) -> Path:
    """Write an authenticated AES-256-GCM backup of named files (no secret path allowed)."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if not passphrase:
        raise MemorySyncError("BAD_PASSPHRASE", "a non-empty passphrase is required")
    base = Path(root).expanduser().resolve()
    members: List[Tuple[str, bytes]] = []
    for rel in relative_paths:
        if is_secret_path(rel):
            raise MemorySyncError("SECRET_PATH", f"refusing to back up {rel!r}")
        path = base / rel
        if not path.is_file():
            raise MemorySyncError("MISSING_FILE", f"{rel} is not a file")
        members.append((rel, path.read_bytes()))
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as archive:
        for rel, data in sorted(members):
            info = tarfile.TarInfo(rel)
            info.size = len(data)
            info.mode = 0o600
            info.mtime = 0
            archive.addfile(info, io.BytesIO(data))
    plaintext = raw.getvalue()
    salt = os.urandom(16)
    nonce = os.urandom(12)
    key = _derive_key(passphrase, salt, n, r, p)
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, BACKUP_MAGIC)
    header = {
        "schema": BACKUP_SCHEMA, "kdf": "scrypt", "n": n, "r": r, "p": p,
        "salt_b64": base64.b64encode(salt).decode("ascii"),
        "nonce_b64": base64.b64encode(nonce).decode("ascii"),
        "plaintext_sha256": _sha256_bytes(plaintext),
        "created_epoch_s": int(time.time()),
        "members": [rel for rel, _ in sorted(members)],
    }
    header_bytes = json.dumps(header, sort_keys=True, separators=(",", ":")).encode("utf-8")
    target = Path(out).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.parent / ("." + target.name + "." + str(os.getpid()) + ".tmp")
    try:
        with temp.open("wb") as handle:
            handle.write(BACKUP_MAGIC)
            handle.write(len(header_bytes).to_bytes(4, "big"))
            handle.write(header_bytes)
            handle.write(ciphertext)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, 0o600)
        os.replace(temp, target)
    finally:
        if temp.exists():
            temp.unlink()
    return target


def restore_backup(archive: Path | str, out_dir: Path | str, passphrase: str) -> Dict[str, Any]:
    """Authenticate and decrypt a backup, then extract without path traversal."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    path = Path(archive).expanduser().resolve()
    data = path.read_bytes()
    if not data.startswith(BACKUP_MAGIC):
        raise MemorySyncError("BAD_BACKUP", "not an OSIRIS memory backup")
    offset = len(BACKUP_MAGIC)
    header_len = int.from_bytes(data[offset:offset + 4], "big")
    offset += 4
    header = json.loads(data[offset:offset + header_len].decode("utf-8"))
    offset += header_len
    if header.get("schema") != BACKUP_SCHEMA:
        raise MemorySyncError("BAD_BACKUP", f"expected {BACKUP_SCHEMA}")
    salt = base64.b64decode(header["salt_b64"], validate=True)
    nonce = base64.b64decode(header["nonce_b64"], validate=True)
    key = _derive_key(passphrase, salt, int(header["n"]), int(header["r"]), int(header["p"]))
    try:
        plaintext = AESGCM(key).decrypt(nonce, data[offset:], BACKUP_MAGIC)
    except InvalidTag:
        raise MemorySyncError("AUTH_FAILED", "wrong passphrase or corrupt backup") from None
    if _sha256_bytes(plaintext) != header["plaintext_sha256"]:
        raise MemorySyncError("DIGEST_MISMATCH", "plaintext digest does not match the header")
    base = Path(out_dir).expanduser().resolve()
    base.mkdir(parents=True, exist_ok=True)
    written = []
    with tarfile.open(fileobj=io.BytesIO(plaintext), mode="r") as archive_file:
        for member in archive_file.getmembers():
            if not member.isfile() or member.name.startswith("/") or ".." in Path(member.name).parts:
                raise MemorySyncError("BAD_MEMBER", f"refusing archive member {member.name!r}")
            if is_secret_path(member.name):
                raise MemorySyncError("SECRET_PATH", f"refusing archive member {member.name!r}")
            target = base / member.name
            if target.exists():
                raise MemorySyncError("CONFLICT", f"{member.name} already exists")
            target.parent.mkdir(parents=True, exist_ok=True)
            source = archive_file.extractfile(member)
            payload = source.read() if source else b""
            target.write_bytes(payload)
            written.append({"relative_path": member.name, "sha256": _sha256_bytes(payload)})
    return {"schema": "osiris.memory-restore/v1", "restored": written, "out_dir": str(base)}


def audit_archive(path: Path | str) -> Dict[str, Any]:
    """Audit member names in a tar archive without extracting or reading content."""
    archive_path = Path(path).expanduser().resolve()
    if not archive_path.is_file():
        raise MemorySyncError("MISSING_ARCHIVE", f"{archive_path} is not a file")
    try:
        with tarfile.open(archive_path, mode="r:*") as archive:
            names = [member.name for member in archive.getmembers()]
    except (tarfile.TarError, OSError) as exc:
        raise MemorySyncError("BAD_ARCHIVE", str(exc)) from None
    secret_paths = sorted(name for name in names if is_secret_path(name))
    return {
        "schema": "osiris.memory-archive-audit/v1",
        "path": str(archive_path),
        "sha256": _sha256_file(archive_path),
        "entries": len(names),
        "secret_paths": secret_paths,
        "clean": not secret_paths,
        "content_read": False,
    }


def write_plan(plan: Mapping[str, Any], path: Path | str) -> Path:
    if plan.get("schema") not in (PLAN_SCHEMA, TRANSFER_SCHEMA):
        raise MemorySyncError("BAD_PLAN", f"expected {PLAN_SCHEMA} or {TRANSFER_SCHEMA}")
    target = Path(path).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(plan, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return target


def write_snapshot(snapshot_data: Mapping[str, Any], path: Path | str) -> Path:
    if snapshot_data.get("schema") != SCHEMA:
        raise MemorySyncError("BAD_SNAPSHOT", f"expected {SCHEMA}")
    target = Path(path).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(snapshot_data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return target


def main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="python -m osiris_cli.memory_sync")
    sub = parser.add_subparsers(dest="action", required=True)
    snap = sub.add_parser("snapshot")
    snap.add_argument("--root", required=True)
    snap.add_argument("--out", required=True)
    snap.add_argument("--ledger", action="append", default=[])
    cmp_ = sub.add_parser("compare")
    cmp_.add_argument("--left", required=True)
    cmp_.add_argument("--right", required=True)
    cmp_.add_argument("--out", required=True)
    audit = sub.add_parser("audit")
    audit.add_argument("--archive", required=True)
    backup = sub.add_parser("backup")
    backup.add_argument("--root", required=True)
    backup.add_argument("--file", action="append", required=True)
    backup.add_argument("--out", required=True)
    backup.add_argument("--passphrase-file", required=True)
    restore = sub.add_parser("restore")
    restore.add_argument("--archive", required=True)
    restore.add_argument("--out-dir", required=True)
    restore.add_argument("--passphrase-file", required=True)
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.action == "snapshot":
        ledgers = tuple(args.ledger) if args.ledger else LEDGERS
        print(write_snapshot(snapshot(args.root, ledgers=ledgers), args.out))
        return 0
    if args.action == "compare":
        left = json.loads(Path(args.left).read_text(encoding="utf-8"))
        right = json.loads(Path(args.right).read_text(encoding="utf-8"))
        print(write_plan(compare(left, right), args.out))
        return 0
    if args.action == "audit":
        print(json.dumps(audit_archive(args.archive), indent=2, sort_keys=True))
        return 0
    passphrase = Path(args.passphrase_file).read_text(encoding="utf-8").strip()
    if args.action == "backup":
        print(encrypted_backup(args.root, args.file, args.out, passphrase))
        return 0
    print(json.dumps(restore_backup(args.archive, args.out_dir, passphrase), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
