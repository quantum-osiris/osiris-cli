"""Lossless byte-exact paste & file-backed artifact ingestion (`osiris.artifact.ingest.v1`).

Terminal keystroke streams are inherently lossy for large scientific documents, OpenQASM 3.0
circuits, DNA-Lang organisms, and unified diffs (terminal emulators may strip bracketed-paste
markers, rewrite CRLF/LF, or wrap lines). This module provides a fail-closed, content-addressed
store under ``$OSIRIS_HOME/artifacts/ingest/`` that preserves untouched raw bytes alongside an
RFC 8785 canonical JSON manifest and an append-only hash-chained ledger.

Invariants (I2, I9, I14, L0):
1. Forbidden secret paths (``.env*``, ``*apikey*.json``, ``*.pem``, ``*.key``, ``*secret*``,
   ``*credentials*``, ``id_rsa*``, ``id_ed25519*``, ``.netrc``) are rejected before open().
2. Raw bytes are written atomically without newline translation, stripping, or UTF-8 mutation.
3. Ingested artifacts always carry ``learnable: false`` until explicit operator promotion.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

from . import chain_lock

try:
    import rfc8785 as _rfc8785
except ImportError:  # pragma: no cover - stdlib JCS fallback
    _rfc8785 = None

DEFAULT_MAX_ARTIFACT_BYTES = 32 * 1024 * 1024

_ALLOWED_ENV_TEMPLATES = frozenset({".env.example", ".env.sample", ".env.template"})
_FORBIDDEN_NAME_GLOBS = (
    ".env",
    ".env.*",
    "envdotlocal*",
    "*apikey*.json",
    "*credentials*",
    "*secret*",
    "*token*",
    "id_rsa*",
    "id_ed25519*",
    "*.pem",
    "*.key",
    "*.age",
    ".netrc",
    ".bash_history",
)
_FORBIDDEN_DIR_NAMES = frozenset({".ssh", "gnupg", ".gnupg"})


class ArtifactIngestError(RuntimeError):
    """Base error raised when lossless artifact ingestion fails."""


class ArtifactIngestDeniedError(ArtifactIngestError):
    """Raised when a candidate path violates SafePathGuard or secret-denial policy."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def jcs_bytes(payload: Mapping[str, Any]) -> bytes:
    plain = dict(payload)
    if _rfc8785 is not None:
        return bytes(_rfc8785.dumps(plain))
    from .execution_capsule import jcs_canonicalize

    return jcs_canonicalize(plain).encode("utf-8")


def resolve_state_root(osiris_home: Optional[Path | str] = None) -> Path:
    """Resolve ``$OSIRIS_HOME`` (or an explicit ``living`` subdir) to the canonical state root."""
    if osiris_home is not None:
        base = Path(osiris_home).expanduser().resolve()
        return base.parent if base.name == "living" else base
    env_home = os.environ.get("OSIRIS_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve()
    return (Path.home() / ".osiris").resolve()


def resolve_ingest_dir(osiris_home: Optional[Path | str] = None) -> Path:
    return resolve_state_root(osiris_home) / "artifacts" / "ingest"


def is_forbidden_secret_path(candidate: Path | str) -> Optional[str]:
    """Return a non-empty denial reason if ``candidate`` matches a protected credential pattern."""
    raw_str = str(candidate)
    p = Path(raw_str)
    low_name = p.name.lower()
    if low_name in _ALLOWED_ENV_TEMPLATES:
        return None
    for part in p.parts:
        if part.lower() in _FORBIDDEN_DIR_NAMES:
            return f"forbidden credential directory {part!r}"
    normalized_parts = [part.lower() for part in p.parts]
    for idx in range(len(normalized_parts) - 1):
        if normalized_parts[idx] == "gh" and normalized_parts[idx + 1] == "hosts.yml":
            return "forbidden GitHub CLI token store 'gh/hosts.yml'"
    for pattern in _FORBIDDEN_NAME_GLOBS:
        if fnmatch.fnmatch(low_name, pattern):
            return f"forbidden secret file pattern {pattern!r}"
    return None


@dataclass(frozen=True)
class IngestedArtifact:
    sha256: str
    byte_length: int
    line_count: int
    has_crlf: bool
    has_trailing_newline: bool
    transport: str
    source_name: str
    learnable: bool
    blob_path: str
    manifest_path: str
    manifest_sha256: str
    ingested_at_utc: str


def _count_raw_lines(raw_bytes: bytes) -> int:
    if not raw_bytes:
        return 0
    lf_count = raw_bytes.count(b"\n")
    if raw_bytes.endswith(b"\n"):
        return lf_count
    if b"\n" not in raw_bytes and b"\r" in raw_bytes:
        cr_count = raw_bytes.count(b"\r")
        return cr_count if raw_bytes.endswith(b"\r") else cr_count + 1
    return lf_count + 1


def _atomic_write_bytes(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".{dest.name}.tmp.{os.getpid()}"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp), str(dest))
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def ingest_bytes_artifact(
    raw_bytes: bytes,
    *,
    source_name: str = "<paste>",
    transport: str = "bracketed_paste",
    osiris_home: Optional[Path | str] = None,
    max_bytes: int = DEFAULT_MAX_ARTIFACT_BYTES,
) -> IngestedArtifact:
    """Persist untouched ``raw_bytes`` + RFC 8785 manifest under ``$OSIRIS_HOME/artifacts/ingest/``."""
    if not isinstance(raw_bytes, (bytes, bytearray)):
        raise TypeError("raw_bytes must be bytes")
    payload = bytes(raw_bytes)
    if len(payload) > max_bytes:
        raise ArtifactIngestError(
            f"Artifact size {len(payload)} bytes exceeds max_bytes ceiling ({max_bytes} bytes)"
        )

    ingest_dir = resolve_ingest_dir(osiris_home)
    ingest_dir.mkdir(parents=True, exist_ok=True)

    digest = hashlib.sha256(payload).hexdigest()
    blob_path = ingest_dir / f"{digest}.bin"
    manifest_path = ingest_dir / f"{digest}.manifest.json"
    ts = _utc_now()
    line_count = _count_raw_lines(payload)
    has_crlf = b"\r\n" in payload
    has_trailing_nl = payload.endswith((b"\n", b"\r"))

    if not blob_path.exists():
        _atomic_write_bytes(blob_path, payload)

    manifest_obj: Dict[str, Any] = {
        "byte_length": len(payload),
        "has_crlf": has_crlf,
        "has_trailing_newline": has_trailing_nl,
        "ingested_at_utc": ts,
        "learnable": False,
        "line_count": line_count,
        "schema": "osiris.artifact.ingest.v1",
        "sha256": digest,
        "source_name": Path(source_name).name if source_name and not source_name.startswith("<") else (source_name or "<paste>"),
        "transport": transport,
    }
    canonical_manifest = jcs_bytes(manifest_obj)
    manifest_sha256 = hashlib.sha256(canonical_manifest).hexdigest()
    _atomic_write_bytes(manifest_path, canonical_manifest + b"\n")

    ledger_path = ingest_dir / "ingest_ledger.jsonl"

    def _build_entry(last: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        entry: Dict[str, Any] = {
            "artifact_sha256": digest,
            "byte_length": len(payload),
            "ingested_at_utc": ts,
            "learnable": False,
            "line_count": line_count,
            "manifest_sha256": manifest_sha256,
            "prev": last["hash"] if last else "0" * 64,
            "schema": "osiris.artifact.ingest.ledger.v1",
            "source_name": manifest_obj["source_name"],
            "transport": transport,
        }
        entry["hash"] = hashlib.sha256(jcs_bytes(entry)).hexdigest()
        return entry

    chain_lock.append_chained(str(ledger_path), _build_entry, sort_keys=True, ensure_ascii=False)

    return IngestedArtifact(
        sha256=digest,
        byte_length=len(payload),
        line_count=line_count,
        has_crlf=has_crlf,
        has_trailing_newline=has_trailing_nl,
        transport=transport,
        source_name=manifest_obj["source_name"],
        learnable=False,
        blob_path=str(blob_path),
        manifest_path=str(manifest_path),
        manifest_sha256=manifest_sha256,
        ingested_at_utc=ts,
    )


def ingest_file_artifact(
    file_path: Path | str,
    *,
    workspace_root: Optional[Path | str] = None,
    osiris_home: Optional[Path | str] = None,
    max_bytes: int = DEFAULT_MAX_ARTIFACT_BYTES,
) -> IngestedArtifact:
    """Validate path against secret-denial and optional workspace confinement, then ingest exact file bytes."""
    raw_input = Path(file_path).expanduser()
    raw_denial = is_forbidden_secret_path(raw_input)
    if raw_denial:
        raise ArtifactIngestDeniedError(f"Refusing to ingest protected file {raw_input.name!r}: {raw_denial}")

    resolved = raw_input.resolve()
    resolved_denial = is_forbidden_secret_path(resolved)
    if resolved_denial:
        raise ArtifactIngestDeniedError(f"Refusing to ingest protected target {resolved.name!r}: {resolved_denial}")

    if workspace_root is not None:
        ws_resolved = Path(workspace_root).expanduser().resolve()
        if not resolved.is_relative_to(ws_resolved):
            raise ArtifactIngestDeniedError(
                f"Candidate path {str(resolved)!r} escapes workspace root {str(ws_resolved)!r}"
            )

    if not resolved.exists() or not resolved.is_file():
        raise FileNotFoundError(f"Artifact source file does not exist: {resolved}")

    st = resolved.stat()
    if st.st_size > max_bytes:
        raise ArtifactIngestError(
            f"File {resolved.name!r} size {st.st_size} bytes exceeds ceiling ({max_bytes} bytes)"
        )

    raw_bytes = resolved.read_bytes()
    return ingest_bytes_artifact(
        raw_bytes,
        source_name=resolved.name,
        transport="file_ingest",
        osiris_home=osiris_home,
        max_bytes=max_bytes,
    )


def verify_ingested_artifact(
    sha256_or_manifest: Path | str,
    *,
    osiris_home: Optional[Path | str] = None,
) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """Verify an ingested artifact's manifest and raw byte blob digest without mutating state."""
    arg = str(sha256_or_manifest).strip()
    ingest_dir = resolve_ingest_dir(osiris_home)
    if arg.endswith(".manifest.json") or os.sep in arg or "/" in arg:
        manifest_path = Path(arg).expanduser().resolve()
    else:
        manifest_path = ingest_dir / f"{arg}.manifest.json"

    if not manifest_path.is_file():
        return False, "ARTIFACT_MANIFEST_MISSING", None
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, "ARTIFACT_MANIFEST_INVALID", None

    if not isinstance(manifest, dict) or manifest.get("schema") != "osiris.artifact.ingest.v1":
        return False, "ARTIFACT_MANIFEST_INVALID", None

    expected_sha = manifest.get("sha256")
    expected_len = manifest.get("byte_length")
    if not isinstance(expected_sha, str) or len(expected_sha) != 64 or not isinstance(expected_len, int):
        return False, "ARTIFACT_MANIFEST_INVALID", None

    blob_path = manifest_path.parent / f"{expected_sha}.bin"
    if not blob_path.is_file():
        return False, "ARTIFACT_BLOB_MISSING", manifest

    raw_bytes = blob_path.read_bytes()
    actual_sha = hashlib.sha256(raw_bytes).hexdigest()
    if len(raw_bytes) != expected_len or actual_sha != expected_sha:
        return False, "ARTIFACT_DIGEST_MISMATCH", manifest
    return True, "OK", manifest
