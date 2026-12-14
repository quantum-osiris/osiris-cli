"""Signed dual-substrate capability advertisements.

Discovery, qualification and authorization are separate fields. A discovered model is not
a qualified model; a signed advertisement is not an authorization to execute. The registry
rejects stale, malformed, replayed, reordered or unauthenticated advertisements.

Identity is deliberately split into logical node, physical device, runtime, signing key and
capability manifest. A software signature is never described as hardware-backed attestation.

The module performs no network calls and starts no subprocess. Local discovery reads the
host's platform, memory, disk and executable paths; model inventories and source digests are
supplied by the caller from their existing authoritative probes.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import platform
import shutil
import time
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Dict, List, MutableSet, Optional, Sequence, Tuple

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric import ed25519

SCHEMA = "osiris.capability-advertisement/v2"
REGISTRY_SCHEMA = "osiris.capability-registry/v2"
MAX_AGE_S = 300
MAX_CLOCK_SKEW_S = 60
MAX_TTL_S = 3600
_REGISTRY_DIR = ("capabilities", "registry.jsonl")


class CapabilityError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _canon(value: Any) -> str:
    from .exec_kernel import canon

    return canon(value)


def _sha256(value: Any) -> str:
    return hashlib.sha256(_canon(value).encode("utf-8")).hexdigest()


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _valid_sha(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def _memory_mb() -> int:
    try:
        with open("/proc/meminfo", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return 0


def _disk_free_mb(path: str = ".") -> int:
    try:
        return int(shutil.disk_usage(path).free // (1024 * 1024))
    except OSError:
        return 0


def _executables() -> Dict[str, str]:
    names = ("git", "python3", "ollama", "adb", "gh", "node", "pytest")
    return {name: (shutil.which(name) or "") for name in names}


def public_key_sha256(public_key: ed25519.Ed25519PublicKey) -> str:
    return hashlib.sha256(public_key.public_bytes_raw()).hexdigest()


@dataclass(frozen=True)
class NodeIdentity:
    """Five identities that must never be conflated."""

    logical_node_id: str
    physical_device: str
    physical_identity_sha256: str
    runtime_identity: str
    signing_key_sha256: str

    def __post_init__(self) -> None:
        if not self.logical_node_id or not self.physical_device or not self.runtime_identity:
            raise CapabilityError("BAD_IDENTITY", "logical, physical and runtime identities are required")
        if not self.physical_device.strip():
            raise CapabilityError("BAD_IDENTITY", "physical_device must be non-empty")
        if not _valid_sha(self.physical_identity_sha256):
            raise CapabilityError("BAD_IDENTITY", "physical_identity_sha256 must be 64 lowercase hex")
        if not _valid_sha(self.signing_key_sha256):
            raise CapabilityError("BAD_IDENTITY", "signing_key_sha256 must be 64 lowercase hex")

    def to_dict(self) -> Dict[str, str]:
        return {f.name: getattr(self, f.name) for f in fields(self)}


def identity_for(*, logical_node_id: str, physical_device: str, physical_identity_material: str,
                 runtime_identity: str, public_key: ed25519.Ed25519PublicKey) -> NodeIdentity:
    """Build an identity record. The serial number itself is not stored, only its digest."""
    return NodeIdentity(
        logical_node_id=logical_node_id,
        physical_device=physical_device,
        physical_identity_sha256=_sha256_text(physical_identity_material),
        runtime_identity=runtime_identity,
        signing_key_sha256=public_key_sha256(public_key),
    )


@dataclass(frozen=True)
class ModelCapability:
    model: str
    digest: str
    capabilities: Tuple[str, ...]
    qualified: bool = False
    qualification_evidence_sha256: str = ""

    def __post_init__(self) -> None:
        if not self.model or not self.digest:
            raise CapabilityError("BAD_MODEL", "model and digest are required")
        if self.qualified and not self.qualification_evidence_sha256:
            raise CapabilityError("QUALIFICATION_WITHOUT_EVIDENCE",
                                  f"{self.model}: qualified requires an evidence hash")
        if self.qualification_evidence_sha256 and not _valid_sha(self.qualification_evidence_sha256):
            raise CapabilityError("BAD_EVIDENCE", "qualification evidence must be a SHA-256 digest")

    def to_dict(self) -> Dict[str, Any]:
        return {"model": self.model, "digest": self.digest,
                "capabilities": list(self.capabilities), "qualified": self.qualified,
                "qualification_evidence_sha256": self.qualification_evidence_sha256}


def _manifest_body(advertisement: "Advertisement") -> Dict[str, Any]:
    return {
        "node": advertisement.node, "substrate": advertisement.substrate,
        "architecture": advertisement.architecture,
        "operating_system": advertisement.operating_system,
        "python_version": advertisement.python_version, "cpu_count": advertisement.cpu_count,
        "memory_available_mb": advertisement.memory_available_mb,
        "disk_free_mb": advertisement.disk_free_mb,
        "executables": dict(advertisement.executables),
        "models": [m.to_dict() for m in advertisement.models],
        "protocols": list(advertisement.protocols),
        "source_revision": advertisement.source_revision,
        "source_digest": advertisement.source_digest,
        "workload": advertisement.workload, "lease_available": advertisement.lease_available,
    }


@dataclass(frozen=True)
class Advertisement:
    schema: str
    node: str
    substrate: str
    architecture: str
    operating_system: str
    python_version: str
    cpu_count: int
    memory_available_mb: int
    disk_free_mb: int
    executables: Dict[str, str]
    models: Tuple[ModelCapability, ...]
    protocols: Tuple[str, ...]
    source_revision: str
    source_digest: str
    workload: str
    lease_available: bool
    observed_epoch_s: int
    expires_epoch_s: int
    sequence: int
    nonce: str
    identity: NodeIdentity
    manifest_sha256: str = ""
    signature_b64: str = ""
    signature_kind: str = "software-ed25519"

    def __post_init__(self) -> None:
        if isinstance(self.identity, dict):
            object.__setattr__(self, "identity", NodeIdentity(**self.identity))
        if any(isinstance(model, dict) for model in self.models):
            object.__setattr__(self, "models", tuple(
                ModelCapability(**model) if isinstance(model, dict) else model
                for model in self.models
            ))
        if self.schema != SCHEMA:
            raise CapabilityError("BAD_SCHEMA", f"expected {SCHEMA}")
        if self.node not in ("node-alpha", "node-beta"):
            raise CapabilityError("BAD_NODE", f"unknown node {self.node!r}")
        if self.substrate not in ("termux", "wsl2", "windows"):
            raise CapabilityError("BAD_SUBSTRATE", f"unknown substrate {self.substrate!r}")
        for name in ("architecture", "operating_system", "python_version", "nonce",
                     "source_revision", "source_digest"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name).strip():
                raise CapabilityError("BAD_FIELD", f"{name} must be non-empty")
        for name in ("cpu_count", "memory_available_mb", "disk_free_mb", "observed_epoch_s",
                     "expires_epoch_s", "sequence"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise CapabilityError("BAD_INT", f"{name} must be a non-negative integer")
        if not self.protocols:
            raise CapabilityError("BAD_PROTOCOL", "at least one protocol is required")
        if not _valid_sha(self.source_digest):
            raise CapabilityError("BAD_SOURCE_DIGEST", "source_digest must be 64 lowercase hex")
        if self.signature_kind != "software-ed25519":
            raise CapabilityError("BAD_SIGNATURE_KIND",
                                  "only software-ed25519 is supported; hardware attestation is not established")
        if self.identity.logical_node_id != self.node:
            raise CapabilityError("IDENTITY_NODE_MISMATCH",
                                  f"identity {self.identity.logical_node_id!r} != node {self.node!r}")
        if self.expires_epoch_s <= self.observed_epoch_s:
            raise CapabilityError("BAD_EXPIRY", "expires_epoch_s must follow observed_epoch_s")
        if self.expires_epoch_s - self.observed_epoch_s > MAX_TTL_S:
            raise CapabilityError("TTL_TOO_LONG", f"capability lifetime must be <= {MAX_TTL_S}s")
        expected = _sha256(_manifest_body(self))
        if self.manifest_sha256 and self.manifest_sha256 != expected:
            raise CapabilityError("MANIFEST_MISMATCH", "manifest_sha256 does not cover the advertised fields")
        if not self.manifest_sha256:
            object.__setattr__(self, "manifest_sha256", expected)

    def body(self) -> Dict[str, Any]:
        return {
            "schema": self.schema, "node": self.node, "substrate": self.substrate,
            "architecture": self.architecture, "operating_system": self.operating_system,
            "python_version": self.python_version, "cpu_count": self.cpu_count,
            "memory_available_mb": self.memory_available_mb, "disk_free_mb": self.disk_free_mb,
            "executables": dict(self.executables),
            "models": [m.to_dict() for m in self.models],
            "protocols": list(self.protocols), "source_revision": self.source_revision,
            "source_digest": self.source_digest, "workload": self.workload,
            "lease_available": self.lease_available, "observed_epoch_s": self.observed_epoch_s,
            "expires_epoch_s": self.expires_epoch_s, "sequence": self.sequence,
            "nonce": self.nonce, "identity": self.identity.to_dict(),
            "manifest_sha256": self.manifest_sha256, "signature_kind": self.signature_kind,
        }

    def to_dict(self) -> Dict[str, Any]:
        return dict(self.body(), signature_b64=self.signature_b64)


def discover(node: str, substrate: str, *, source_revision: str, source_digest: str,
             identity: NodeIdentity, models: Sequence[ModelCapability] = (),
             protocols: Sequence[str] = ("osiris.edge-ipc/v1",), workload: str = "",
             lease_available: bool = True, sequence: int = 1, ttl_s: int = 120,
             now_epoch_s: Optional[int] = None, nonce: Optional[str] = None) -> Advertisement:
    """Measure this host and build an unsigned advertisement."""
    now = int(time.time()) if now_epoch_s is None else int(now_epoch_s)
    return Advertisement(
        schema=SCHEMA, node=node, substrate=substrate,
        architecture=platform.machine(), operating_system=platform.platform(),
        python_version=platform.python_version(), cpu_count=os.cpu_count() or 0,
        memory_available_mb=_memory_mb(), disk_free_mb=_disk_free_mb(),
        executables=_executables(), models=tuple(models), protocols=tuple(protocols),
        source_revision=source_revision, source_digest=source_digest,
        workload=workload, lease_available=lease_available,
        observed_epoch_s=now, expires_epoch_s=now + ttl_s, sequence=sequence,
        nonce=nonce or os.urandom(12).hex(), identity=identity,
    )


def sign(advertisement: Advertisement, private_key: ed25519.Ed25519PrivateKey) -> Advertisement:
    if not isinstance(advertisement, Advertisement):
        raise CapabilityError("NOT_AN_ADVERTISEMENT", "sign expects an Advertisement")
    fingerprint = public_key_sha256(private_key.public_key())
    if advertisement.identity.signing_key_sha256 != fingerprint:
        raise CapabilityError("SIGNING_IDENTITY_MISMATCH",
                              "the advertisement names a different signing key")
    signature = private_key.sign(_canon(advertisement.body()).encode("utf-8"))
    return Advertisement(**dict(
        {f.name: getattr(advertisement, f.name) for f in fields(Advertisement)},
        signature_b64=base64.b64encode(signature).decode("ascii"),
    ))


def verify(advertisement: Advertisement, public_key: ed25519.Ed25519PublicKey,
           *, now_epoch_s: Optional[int] = None, seen_nonces: Optional[MutableSet[str]] = None,
           last_sequences: Optional[Dict[str, int]] = None) -> None:
    if not isinstance(advertisement, Advertisement) or advertisement.schema != SCHEMA:
        raise CapabilityError("BAD_ADVERTISEMENT", "not an osiris capability advertisement")
    if not advertisement.signature_b64:
        raise CapabilityError("UNSIGNED", "the advertisement has no signature")
    if advertisement.identity.signing_key_sha256 != public_key_sha256(public_key):
        raise CapabilityError("SIGNING_KEY_MISMATCH", "public key does not match the advertised identity")
    now = int(time.time()) if now_epoch_s is None else int(now_epoch_s)
    if now - advertisement.observed_epoch_s > MAX_AGE_S:
        raise CapabilityError("STALE", f"advertisement is {now - advertisement.observed_epoch_s}s old")
    if advertisement.observed_epoch_s - now > MAX_CLOCK_SKEW_S:
        raise CapabilityError("CLOCK_SKEW", "advertisement is from the future")
    if now >= advertisement.expires_epoch_s:
        raise CapabilityError("EXPIRED", "advertisement capability window has closed")
    if seen_nonces is not None and advertisement.nonce in seen_nonces:
        raise CapabilityError("REPLAYED", "nonce was already accepted")
    if last_sequences is not None:
        previous = last_sequences.get(advertisement.node, 0)
        if advertisement.sequence <= previous:
            raise CapabilityError("STALE_SEQUENCE",
                                  f"sequence {advertisement.sequence} <= last {previous}")
    try:
        signature = base64.b64decode(advertisement.signature_b64, validate=True)
        public_key.verify(signature, _canon(advertisement.body()).encode("utf-8"))
    except (InvalidSignature, ValueError):
        raise CapabilityError("BAD_SIGNATURE", "signature does not verify") from None
    if seen_nonces is not None:
        seen_nonces.add(advertisement.nonce)
    if last_sequences is not None:
        last_sequences[advertisement.node] = advertisement.sequence


TRUST_SCHEMA = "osiris.node-trust/v1"


class TrustStore:
    """Independently enrolled node signing keys. An advertisement never enrolls itself."""

    def __init__(self, state_root: Optional[Path | str] = None) -> None:
        root = Path(state_root).expanduser().resolve() if state_root else _default_root()
        self.path = root / "capabilities" / "trust.json"

    def _load(self) -> Dict[str, Any]:
        if not self.path.is_file():
            return {"schema": TRUST_SCHEMA, "nodes": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise CapabilityError("CORRUPT_TRUST", str(exc)) from None
        if not isinstance(data, dict) or data.get("schema") != TRUST_SCHEMA:
            raise CapabilityError("CORRUPT_TRUST", f"expected {TRUST_SCHEMA}")
        return data

    def _save(self, data: Dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(temporary, 0o600)
        os.replace(temporary, self.path)

    def enroll(self, node: str, public_key: ed25519.Ed25519PublicKey, *,
               authorized_by: str, replace: bool = False) -> Dict[str, str]:
        if node not in ("node-alpha", "node-beta"):
            raise CapabilityError("BAD_NODE", f"unknown node {node!r}")
        if not authorized_by or not authorized_by.strip():
            raise CapabilityError("AUTHORIZATION_REQUIRED", "enrollment needs an operator authorization id")
        data = self._load()
        existing = data["nodes"].get(node)
        fingerprint = public_key_sha256(public_key)
        if existing and not replace:
            raise CapabilityError("ALREADY_ENROLLED", f"{node} already has an enrolled key")
        data["nodes"][node] = {
            "public_key_b64": base64.b64encode(public_key.public_bytes_raw()).decode("ascii"),
            "signing_key_sha256": fingerprint,
            "authorized_by": authorized_by.strip(),
            "enrolled_epoch_s": int(time.time()),
        }
        self._save(data)
        return {"node": node, "signing_key_sha256": fingerprint, "authorized_by": authorized_by.strip()}

    def public_key(self, node: str) -> ed25519.Ed25519PublicKey:
        entry = self._load()["nodes"].get(node)
        if not entry:
            raise CapabilityError("UNTRUSTED_NODE", f"{node} has no enrolled key")
        try:
            raw = base64.b64decode(entry["public_key_b64"], validate=True)
            key = ed25519.Ed25519PublicKey.from_public_bytes(raw)
        except (KeyError, ValueError):
            raise CapabilityError("CORRUPT_TRUST", f"{node} has a malformed enrolled key") from None
        if public_key_sha256(key) != entry.get("signing_key_sha256"):
            raise CapabilityError("CORRUPT_TRUST", f"{node} fingerprint does not match its key")
        return key

    def fingerprint(self, node: str) -> str:
        return public_key_sha256(self.public_key(node))


class CapabilityRegistry:
    """Append-only verified registry. Unverified advertisements are never written."""

    def __init__(self, state_root: Optional[Path | str] = None) -> None:
        root = Path(state_root).expanduser().resolve() if state_root else _default_root()
        self.path = root.joinpath(*_REGISTRY_DIR)
        self.root = root
        self._nonces: MutableSet[str] = set()
        self._sequences: Dict[str, int] = {}
        for row in self.rows():
            advertisement = row.get("advertisement", {})
            if advertisement.get("nonce"):
                self._nonces.add(str(advertisement["nonce"]))
            node = str(advertisement.get("node") or "")
            sequence = advertisement.get("sequence")
            if node and isinstance(sequence, int):
                self._sequences[node] = max(self._sequences.get(node, 0), sequence)

    def add_trusted(self, advertisement: Advertisement, trust: "TrustStore",
                    *, now_epoch_s: Optional[int] = None) -> Dict[str, Any]:
        """Add only when the advertisement's signing key is independently enrolled."""
        try:
            public_key = trust.public_key(advertisement.node)
        except CapabilityError as exc:
            raise CapabilityError("UNTRUSTED_NODE", f"{advertisement.node} has no enrolled key") from exc
        if advertisement.identity.signing_key_sha256 != public_key_sha256(public_key):
            raise CapabilityError("UNTRUSTED_KEY",
                                  "the advertisement was not signed by the enrolled node key")
        return self.add(advertisement, public_key, now_epoch_s=now_epoch_s)

    def add(self, advertisement: Advertisement, public_key: ed25519.Ed25519PublicKey,
            *, now_epoch_s: Optional[int] = None) -> Dict[str, Any]:
        verify(advertisement, public_key, now_epoch_s=now_epoch_s,
               seen_nonces=self._nonces, last_sequences=self._sequences)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        row = {"schema": REGISTRY_SCHEMA, "advertisement": advertisement.to_dict(),
               "body_sha256": _sha256(advertisement.body())}
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        return row

    def rows(self) -> List[Dict[str, Any]]:
        if not self.path.is_file():
            return []
        rows = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
        return rows

    def latest(self, node: str) -> Optional[Advertisement]:
        found = [row for row in self.rows()
                 if row.get("advertisement", {}).get("node") == node]
        if not found:
            return None
        return Advertisement(**found[-1]["advertisement"])

    def nodes(self) -> Tuple[str, ...]:
        return tuple(sorted({row["advertisement"]["node"] for row in self.rows()}))


def _default_root() -> Path:
    env = os.environ.get("OSIRIS_HOME")
    return (Path(env).expanduser() if env else Path.home() / ".osiris").resolve()


def main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="python -m osiris_cli.capability_registry")
    parser.add_argument("--node", choices=("node-alpha", "node-beta"), required=True)
    parser.add_argument("--substrate", choices=("termux", "wsl2", "windows"), required=True)
    parser.add_argument("--source-revision", required=True)
    parser.add_argument("--source-digest", required=True)
    parser.add_argument("--identity-file", required=True,
                        help="JSON {logical_node_id, physical_device, physical_identity_material, runtime_identity}")
    parser.add_argument("--models-file", default="",
                        help="JSON list of {model,digest,capabilities,qualified,qualification_evidence_sha256}")
    parser.add_argument("--sequence", type=int, default=1)
    parser.add_argument("--ttl-s", type=int, default=120)
    parser.add_argument("--workload", default="")
    parser.add_argument("--out", default="")
    args = parser.parse_args(list(argv) if argv is not None else None)
    identity_data = json.loads(Path(args.identity_file).read_text(encoding="utf-8"))
    # The signing key is loaded only to derive its public fingerprint; the private bytes never leave.
    from .edge_ipc_client import get_private_key

    private_key = get_private_key(Path(identity_data["key_dir"]) if identity_data.get("key_dir") else None)
    identity = identity_for(
        logical_node_id=identity_data["logical_node_id"],
        physical_device=identity_data["physical_device"],
        physical_identity_material=identity_data["physical_identity_material"],
        runtime_identity=identity_data["runtime_identity"],
        public_key=private_key.public_key(),
    )
    models = ()
    if args.models_file:
        data = json.loads(Path(args.models_file).read_text(encoding="utf-8"))
        models = tuple(ModelCapability(
            model=str(item["model"]), digest=str(item["digest"]),
            capabilities=tuple(str(c) for c in item.get("capabilities", ())),
            qualified=bool(item.get("qualified", False)),
            qualification_evidence_sha256=str(item.get("qualification_evidence_sha256", "")),
        ) for item in data)
    advertisement = discover(args.node, args.substrate, source_revision=args.source_revision,
                             source_digest=args.source_digest, identity=identity, models=models,
                             workload=args.workload, sequence=args.sequence, ttl_s=args.ttl_s)
    signed = sign(advertisement, private_key)
    text = json.dumps(signed.to_dict(), indent=2, sort_keys=True) + "\n"
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
