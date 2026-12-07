"""Lossless byte-exact paste & file-backed artifact ingestion (`osiris.artifact.ingest.v1`).

Terminal keystroke streams are inherently lossy for large scientific documents, OpenQASM 3.0
circuits, DNA-Lang organisms, and unified diffs (terminal emulators may strip bracketed-paste
markers, rewrite CRLF/LF, or wrap lines). This module provides a fail-closed, content-addressed
store under ``$OSIRIS_HOME/artifacts/ingest/`` that preserves untouched raw bytes alongside an
RFC 8785 canonical JSON manifest and an append-only hash-chained ledger.

Invariants (I2, I9, I14, I15, L0, WP3):
1. Forbidden secret paths (``.env*``, ``*apikey*.json``, ``*.pem``, ``*.key``, ``*secret*``,
   ``*credentials*``, ``id_rsa*``, ``id_ed25519*``, ``.netrc``) are rejected before open().
2. File ingestion uses streaming 64 KiB SHA-256 hashing and atomic writes without newline
   translation, stripping, or UTF-8 mutation.
3. Ingested raw artifacts always carry ``learnable: false`` and ``training_eligible: false``;
   automatic training enrollment during ingestion is prohibited.
4. Scientific manifests are parsed strictly (rejecting NaN/Infinity, truncated JSON, and
   missing required provenance fields) without model reconstruction.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

from . import chain_lock

try:
    import rfc8785 as _rfc8785
except ImportError:  # pragma: no cover - stdlib JCS fallback
    _rfc8785 = None

DEFAULT_MAX_ARTIFACT_BYTES = 32 * 1024 * 1024
DEFAULT_CONTEXT_EXCERPT_BYTES = 32_000
STREAM_CHUNK_BYTES = 65_536

VALID_ARTIFACT_KINDS = frozenset(
    {
        "raw_artifact",
        "conversational_content",
        "retrieval_note",
        "eligible_training_sample",
        "validated_scientific_evidence",
    }
)
_CANONICAL_EXECUTION_CLASSES = frozenset(
    {"EDGE_MOBILE", "CLASSICAL_SIMULATOR", "HARDWARE_EMULATOR", "PHYSICAL_QPU"}
)
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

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
    """Base error raised when lossless artifact ingestion or validation fails."""


class ArtifactIngestDeniedError(ArtifactIngestError):
    """Raised when a candidate path or training-enrollment flag violates governance policy."""


class ScientificManifestError(ArtifactIngestError):
    """Raised when a scientific evidence manifest is malformed, truncated, or non-finite."""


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


def estimate_context_tokens(byte_length: int) -> int:
    if byte_length <= 0:
        return 0
    return max(1, (int(byte_length) + 3) // 4)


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
    owner: str = "operator"
    artifact_kind: str = "raw_artifact"
    training_eligible: bool = False
    estimated_tokens: int = 0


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


def _validate_ingest_classification(artifact_kind: str, owner: str) -> Tuple[str, str]:
    if artifact_kind not in VALID_ARTIFACT_KINDS:
        raise ArtifactIngestError(
            f"Unknown artifact_kind {artifact_kind!r}; expected one of {sorted(VALID_ARTIFACT_KINDS)}"
        )
    if artifact_kind == "eligible_training_sample":
        raise ArtifactIngestDeniedError(
            "Direct ingestion as 'eligible_training_sample' is prohibited; promote only after governed review"
        )
    clean_owner = (owner or "").strip()
    if not clean_owner:
        raise ArtifactIngestError("Artifact owner must be non-empty")
    return artifact_kind, clean_owner


def _seal_manifest_and_ledger(
    *,
    ingest_dir: Path,
    digest: str,
    byte_length: int,
    line_count: int,
    has_crlf: bool,
    has_trailing_nl: bool,
    source_name: str,
    transport: str,
    owner: str,
    artifact_kind: str,
) -> IngestedArtifact:
    blob_path = ingest_dir / f"{digest}.bin"
    manifest_path = ingest_dir / f"{digest}.manifest.json"
    ts = _utc_now()
    est_tokens = estimate_context_tokens(byte_length)
    clean_source = (
        Path(source_name).name
        if source_name and not source_name.startswith("<")
        else (source_name or "<paste>")
    )

    manifest_obj: Dict[str, Any] = {
        "artifact_kind": artifact_kind,
        "byte_length": byte_length,
        "estimated_tokens": est_tokens,
        "has_crlf": has_crlf,
        "has_trailing_newline": has_trailing_nl,
        "ingested_at_utc": ts,
        "learnable": False,
        "line_count": line_count,
        "owner": owner,
        "schema": "osiris.artifact.ingest.v1",
        "sha256": digest,
        "source_name": clean_source,
        "training_eligible": False,
        "transport": transport,
    }
    canonical_manifest = jcs_bytes(manifest_obj)
    manifest_sha256 = hashlib.sha256(canonical_manifest).hexdigest()
    _atomic_write_bytes(manifest_path, canonical_manifest + b"\n")

    ledger_path = ingest_dir / "ingest_ledger.jsonl"

    def _build_entry(last: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        entry: Dict[str, Any] = {
            "artifact_kind": artifact_kind,
            "artifact_sha256": digest,
            "byte_length": byte_length,
            "estimated_tokens": est_tokens,
            "ingested_at_utc": ts,
            "learnable": False,
            "line_count": line_count,
            "manifest_sha256": manifest_sha256,
            "owner": owner,
            "prev": last["hash"] if last else "0" * 64,
            "schema": "osiris.artifact.ingest.ledger.v1",
            "source_name": clean_source,
            "training_eligible": False,
            "transport": transport,
        }
        entry["hash"] = hashlib.sha256(jcs_bytes(entry)).hexdigest()
        return entry

    chain_lock.append_chained(str(ledger_path), _build_entry, sort_keys=True, ensure_ascii=False)

    return IngestedArtifact(
        sha256=digest,
        byte_length=byte_length,
        line_count=line_count,
        has_crlf=has_crlf,
        has_trailing_newline=has_trailing_nl,
        transport=transport,
        source_name=clean_source,
        learnable=False,
        blob_path=str(blob_path),
        manifest_path=str(manifest_path),
        manifest_sha256=manifest_sha256,
        ingested_at_utc=ts,
        owner=owner,
        artifact_kind=artifact_kind,
        training_eligible=False,
        estimated_tokens=est_tokens,
    )


def ingest_bytes_artifact(
    raw_bytes: bytes,
    *,
    source_name: str = "<paste>",
    transport: str = "bracketed_paste",
    owner: str = "operator",
    artifact_kind: str = "raw_artifact",
    osiris_home: Optional[Path | str] = None,
    max_bytes: int = DEFAULT_MAX_ARTIFACT_BYTES,
) -> IngestedArtifact:
    """Persist untouched ``raw_bytes`` + RFC 8785 manifest under ``$OSIRIS_HOME/artifacts/ingest/``."""
    if not isinstance(raw_bytes, (bytes, bytearray)):
        raise TypeError("raw_bytes must be bytes")
    checked_kind, checked_owner = _validate_ingest_classification(artifact_kind, owner)
    payload = bytes(raw_bytes)
    if len(payload) > max_bytes:
        raise ArtifactIngestError(
            f"Artifact size {len(payload)} bytes exceeds max_bytes ceiling ({max_bytes} bytes)"
        )

    ingest_dir = resolve_ingest_dir(osiris_home)
    ingest_dir.mkdir(parents=True, exist_ok=True)

    digest = hashlib.sha256(payload).hexdigest()
    blob_path = ingest_dir / f"{digest}.bin"
    if not blob_path.exists():
        _atomic_write_bytes(blob_path, payload)

    return _seal_manifest_and_ledger(
        ingest_dir=ingest_dir,
        digest=digest,
        byte_length=len(payload),
        line_count=_count_raw_lines(payload),
        has_crlf=(b"\r\n" in payload),
        has_trailing_nl=payload.endswith((b"\n", b"\r")),
        source_name=source_name,
        transport=transport,
        owner=checked_owner,
        artifact_kind=checked_kind,
    )


def ingest_file_artifact(
    file_path: Path | str,
    *,
    workspace_root: Optional[Path | str] = None,
    owner: str = "operator",
    artifact_kind: str = "raw_artifact",
    osiris_home: Optional[Path | str] = None,
    max_bytes: int = DEFAULT_MAX_ARTIFACT_BYTES,
) -> IngestedArtifact:
    """Stream-hash (64 KiB chunks) and atomically store exact file bytes after secret & confinement checks."""
    checked_kind, checked_owner = _validate_ingest_classification(artifact_kind, owner)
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

    ingest_dir = resolve_ingest_dir(osiris_home)
    ingest_dir.mkdir(parents=True, exist_ok=True)
    staging_tmp = ingest_dir / f".stream.tmp.{os.getpid()}.{os.urandom(4).hex()}"

    hasher = hashlib.sha256()
    total_bytes = 0
    lf_count = 0
    cr_count = 0
    has_crlf = False
    prev_ended_cr = False
    last_byte = b""

    try:
        with open(resolved, "rb") as src_fh:
            expected_size = os.fstat(src_fh.fileno()).st_size
            if expected_size > max_bytes:
                raise ArtifactIngestError(
                    f"File {resolved.name!r} size {expected_size} bytes exceeds ceiling ({max_bytes} bytes)"
                )
            fd = os.open(str(staging_tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as dst_fh:
                while True:
                    chunk = src_fh.read(STREAM_CHUNK_BYTES)
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    if total_bytes > max_bytes:
                        raise ArtifactIngestError(
                            f"File {resolved.name!r} exceeded max_bytes ({max_bytes}) while streaming"
                        )
                    hasher.update(chunk)
                    dst_fh.write(chunk)
                    lf_count += chunk.count(b"\n")
                    cr_count += chunk.count(b"\r")
                    if (prev_ended_cr and chunk.startswith(b"\n")) or (b"\r\n" in chunk):
                        has_crlf = True
                    prev_ended_cr = chunk.endswith(b"\r")
                    last_byte = chunk[-1:]
                dst_fh.flush()
                os.fsync(dst_fh.fileno())

        if total_bytes != expected_size:
            raise ArtifactIngestError(
                f"Concurrent truncation/growth detected on {resolved.name!r}: expected {expected_size} B, read {total_bytes} B"
            )

        digest = hasher.hexdigest()
        blob_path = ingest_dir / f"{digest}.bin"
        if blob_path.exists():
            staging_tmp.unlink()
        else:
            os.replace(str(staging_tmp), str(blob_path))
    except Exception:
        try:
            if staging_tmp.exists():
                staging_tmp.unlink()
        except OSError:
            pass
        raise

    if total_bytes == 0:
        line_count = 0
    elif last_byte == b"\n":
        line_count = lf_count
    elif lf_count == 0 and cr_count > 0:
        line_count = cr_count if last_byte == b"\r" else cr_count + 1
    else:
        line_count = lf_count + 1
    has_trailing_nl = last_byte in (b"\n", b"\r")

    return _seal_manifest_and_ledger(
        ingest_dir=ingest_dir,
        digest=digest,
        byte_length=total_bytes,
        line_count=line_count,
        has_crlf=has_crlf,
        has_trailing_nl=has_trailing_nl,
        source_name=resolved.name,
        transport="file_ingest",
        owner=checked_owner,
        artifact_kind=checked_kind,
    )


def verify_ingested_artifact(
    sha256_or_manifest: Path | str,
    *,
    osiris_home: Optional[Path | str] = None,
) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """Verify an ingested artifact's manifest and raw byte blob digest via streaming SHA-256."""
    arg = str(sha256_or_manifest).strip()
    ingest_dir = resolve_ingest_dir(osiris_home)
    if arg.endswith(".manifest.json") or os.sep in arg or "/" in arg:
        manifest_path = Path(arg).expanduser().resolve()
    else:
        manifest_path = ingest_dir / f"{arg}.manifest.json"

    if not manifest_path.is_file():
        return False, "ARTIFACT_MANIFEST_MISSING", None
    try:
        manifest = json.loads(
            manifest_path.read_text(encoding="utf-8"),
            parse_constant=lambda c: (_ for _ in ()).throw(ValueError(f"Non-finite JSON constant {c}")),
        )
    except (OSError, ValueError):
        return False, "ARTIFACT_MANIFEST_INVALID", None

    if not isinstance(manifest, dict) or manifest.get("schema") != "osiris.artifact.ingest.v1":
        return False, "ARTIFACT_MANIFEST_INVALID", None

    expected_sha = manifest.get("sha256")
    expected_len = manifest.get("byte_length")
    if (
        not isinstance(expected_sha, str)
        or not _SHA256_HEX_RE.match(expected_sha)
        or isinstance(expected_len, bool)
        or not isinstance(expected_len, int)
        or expected_len < 0
    ):
        return False, "ARTIFACT_MANIFEST_INVALID", None

    blob_path = manifest_path.parent / f"{expected_sha}.bin"
    if not blob_path.is_file():
        return False, "ARTIFACT_BLOB_MISSING", manifest

    hasher = hashlib.sha256()
    actual_len = 0
    with open(blob_path, "rb") as fh:
        while True:
            chunk = fh.read(STREAM_CHUNK_BYTES)
            if not chunk:
                break
            actual_len += len(chunk)
            hasher.update(chunk)
    if actual_len != expected_len or hasher.hexdigest() != expected_sha:
        return False, "ARTIFACT_DIGEST_MISMATCH", manifest
    return True, "OK", manifest


def retrieve_attributed_artifact(
    sha256_digest: str,
    *,
    max_context_bytes: int = DEFAULT_CONTEXT_EXCERPT_BYTES,
    osiris_home: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Verify integrity first, then return an attributable, context-budgeted view without mutating the blob."""
    if max_context_bytes <= 0:
        raise ValueError("max_context_bytes must be positive")
    ok, code, manifest = verify_ingested_artifact(sha256_digest, osiris_home=osiris_home)
    if not ok or manifest is None:
        raise ArtifactIngestError(f"Cannot retrieve unverified artifact {sha256_digest!r}: {code}")

    blob_path = resolve_ingest_dir(osiris_home) / f"{manifest['sha256']}.bin"
    total_bytes = int(manifest["byte_length"])
    with open(blob_path, "rb") as fh:
        excerpt_raw = fh.read(max_context_bytes)
    truncated = total_bytes > max_context_bytes
    return {
        "artifact_kind": manifest.get("artifact_kind", "raw_artifact"),
        "blob_path": str(blob_path),
        "byte_length": total_bytes,
        "content": excerpt_raw.decode("utf-8", errors="replace"),
        "estimated_context_tokens": estimate_context_tokens(len(excerpt_raw)),
        "estimated_total_tokens": estimate_context_tokens(total_bytes),
        "excerpt_bytes": len(excerpt_raw),
        "learnable": False,
        "owner": manifest.get("owner", "operator"),
        "sha256": manifest["sha256"],
        "source_name": manifest["source_name"],
        "training_eligible": False,
        "truncated_for_context": truncated,
    }


def validate_scientific_manifest(raw: bytes | str) -> Dict[str, Any]:
    """Strictly parse and validate a scientific evidence manifest; reject truncated or non-finite records."""
    if isinstance(raw, bytes):
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ScientificManifestError(f"Scientific manifest is not valid UTF-8: {exc}") from exc
    elif isinstance(raw, str):
        text = raw
    else:
        raise ScientificManifestError("Scientific manifest input must be bytes or str")

    stripped = text.strip()
    if not stripped:
        raise ScientificManifestError("Scientific manifest is empty")

    def _reject_nonfinite(constant: str) -> Any:
        raise ScientificManifestError(f"Non-finite numeric constant {constant!r} forbidden in scientific manifest")

    try:
        parsed = json.loads(stripped, parse_constant=_reject_nonfinite)
    except ScientificManifestError:
        raise
    except ValueError as exc:
        raise ScientificManifestError(f"Truncated or malformed JSON in scientific manifest: {exc}") from exc

    if not isinstance(parsed, dict):
        raise ScientificManifestError("Scientific manifest root must be a JSON object")

    required_keys = ("schema", "sha256", "byte_length", "execution_class")
    missing = [k for k in required_keys if k not in parsed]
    if missing:
        raise ScientificManifestError(f"Scientific manifest missing required field(s): {', '.join(missing)}")

    if not isinstance(parsed["schema"], str) or not parsed["schema"].strip():
        raise ScientificManifestError("Scientific manifest 'schema' must be a non-empty string")
    if not isinstance(parsed["sha256"], str) or not _SHA256_HEX_RE.match(parsed["sha256"]):
        raise ScientificManifestError("Scientific manifest 'sha256' must be a lowercase 64-char hex digest")
    byte_len = parsed["byte_length"]
    if isinstance(byte_len, bool) or not isinstance(byte_len, int) or byte_len < 0:
        raise ScientificManifestError("Scientific manifest 'byte_length' must be a non-negative integer")
    if parsed["execution_class"] not in _CANONICAL_EXECUTION_CLASSES:
        raise ScientificManifestError(
            f"Scientific manifest 'execution_class' must be one of {sorted(_CANONICAL_EXECUTION_CLASSES)}"
        )
    if parsed["execution_class"] in ("CLASSICAL_SIMULATOR", "HARDWARE_EMULATOR") and parsed.get("hardware") is True:
        raise ScientificManifestError(
            f"Execution class {parsed['execution_class']} must never assert hardware=true"
        )
    return parsed


def run_ingest_cli(argv: Sequence[str]) -> int:
    """CLI entry point for `osiris ingest <path>` and `osiris ingest verify <sha256>`."""
    parser = argparse.ArgumentParser(prog="osiris ingest", description="Lossless content-addressed artifact ingestion")
    parser.add_argument("target", help="File path to ingest, or 'verify'")
    parser.add_argument("reference", nargs="?", default=None, help="SHA-256 or manifest path when target == 'verify'")
    parser.add_argument("--owner", default="operator", help="Explicit artifact owner attribution")
    parser.add_argument(
        "--kind",
        default="raw_artifact",
        choices=sorted(VALID_ARTIFACT_KINDS - {"eligible_training_sample"}),
        help="Governed artifact classification",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit canonical JSON output")
    args = parser.parse_args(list(argv))

    if args.target == "verify":
        if not args.reference:
            print("osiris ingest verify: missing <sha256 | manifest-path>")
            return 2
        ok, code, manifest = verify_ingested_artifact(args.reference)
        if args.as_json:
            print(json.dumps({"code": code, "manifest": manifest, "ok": ok}, sort_keys=True))
        elif ok and manifest is not None:
            print(f"[VERIFIED] {manifest['sha256']} ({manifest['byte_length']} bytes, {manifest['source_name']})")
        else:
            print(f"[FAILED] {code}")
        return 0 if ok else 1

    try:
        art = ingest_file_artifact(args.target, owner=args.owner, artifact_kind=args.kind)
    except (OSError, ArtifactIngestError) as exc:
        if args.as_json:
            print(json.dumps({"error": str(exc), "ok": False}, sort_keys=True))
        else:
            print(f"[DENIED] {exc}")
        return 1

    if args.as_json:
        print(
            json.dumps(
                {
                    "artifact_kind": art.artifact_kind,
                    "blob_path": art.blob_path,
                    "byte_length": art.byte_length,
                    "estimated_tokens": art.estimated_tokens,
                    "learnable": art.learnable,
                    "line_count": art.line_count,
                    "manifest_path": art.manifest_path,
                    "ok": True,
                    "owner": art.owner,
                    "sha256": art.sha256,
                    "source_name": art.source_name,
                    "training_eligible": art.training_eligible,
                },
                sort_keys=True,
            )
        )
    else:
        print(
            f"[INGESTED] {art.source_name} -> sha256:{art.sha256} "
            f"({art.byte_length} bytes, {art.line_count} lines, kind={art.artifact_kind}, training_eligible=False)"
        )
    return 0
