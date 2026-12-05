# Portions adapted from microsoft/agent-framework@567e4d458b59b83ac9b19088a43a2853094c6df1
# python/packages/core/agent_framework/_workflows/_checkpoint.py (the checkpoint record: workflow
# name, graph signature, messages, state, pending requests, previous checkpoint; the storage
# interface: save / load / list / latest; in-memory and file storage).
# MIT License, Copyright (c) Microsoft Corporation. See THIRD_PARTY_NOTICES.md and PORT_MAP.md.
"""Workflow checkpoints: what a paused or interrupted workflow run needs to continue.

Deliberate differences from the source:

* No pickle. The source encodes non-JSON values with pickle (``_checkpoint_encoding.py``) and
  narrows what may be rebuilt with an allowlist it calls "not a security boundary". Here a value
  is written only if it is JSON (``None``, bool, int, finite float, str, list, tuple, dict with
  str keys) or an instance of a type registered with ``register_checkpoint_type``; anything else
  refuses to checkpoint. Reading rebuilds only registered types, so a checkpoint file cannot make
  this process construct an arbitrary class.
* ``FileCheckpointStorage`` keeps one hash-chained JSONL file per workflow name. A checkpoint's id
  is its record hash, and reading a file verifies the whole chain first, so an edited or
  truncated-in-the-middle file is refused instead of resumed.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import os
import re
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Type

from ._types import AgentResponse, Content, Message, UsageDetails, canonical_json

CHECKPOINT_SCHEMA = "osiris.workflow.checkpoint.v1"
GENESIS = "0" * 64
_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


class CheckpointError(RuntimeError):
    """A checkpoint could not be written, found or trusted."""


class CheckpointEncodingError(CheckpointError):
    """A value in the workflow's state is not JSON and its type is not registered."""


class CheckpointIntegrityError(CheckpointError):
    """A checkpoint file's hash chain does not verify."""


# ── encoding ────────────────────────────────────────────────────────────────────────────────

Encoder = Callable[[Any], Any]
Decoder = Callable[[Any], Any]
_REGISTRY: Dict[str, Tuple[type, Encoder, Decoder]] = {}
_BY_TYPE: Dict[type, str] = {}
_BUILTIN_RESPONSE_TYPES: Dict[str, type] = {"bool": bool, "int": int, "float": float, "str": str,
                                            "dict": dict, "list": list}


def _type_name(cls: type) -> str:
    return f"{cls.__module__}:{cls.__qualname__}"


def register_checkpoint_type(cls: type, *, encode: Optional[Encoder] = None, decode: Optional[Decoder] = None,
                             name: Optional[str] = None) -> type:
    """Allow instances of ``cls`` in checkpoints. A dataclass needs no functions: its fields are
    encoded in turn and passed back to its constructor. Other classes need ``encode`` (instance ->
    encodable value) and ``decode`` (that value -> instance). Usable as a class decorator."""
    key = name or _type_name(cls)
    if encode is None or decode is None:
        if not dataclasses.is_dataclass(cls):
            raise TypeError(f"{cls.__qualname__} is not a dataclass; give encode and decode functions")
        names = [f.name for f in dataclasses.fields(cls) if f.init]

        def encode(value: Any, _names: List[str] = names) -> Any:
            return {n: getattr(value, n) for n in _names}

        def decode(value: Any, _cls: type = cls) -> Any:
            return _cls(**value)
    existing = _REGISTRY.get(key)
    if existing is not None and existing[0] is not cls:
        raise TypeError(f"checkpoint type name {key!r} is already registered for another class")
    _REGISTRY[key] = (cls, encode, decode)
    _BY_TYPE[cls] = key
    return cls


def encode_value(value: Any) -> Any:
    """Encode ``value`` for a checkpoint, or raise CheckpointEncodingError."""
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise CheckpointEncodingError("a non-finite float cannot be checkpointed")
        return value
    if isinstance(value, list):
        return [encode_value(v) for v in value]
    if isinstance(value, tuple) and type(value) is tuple:
        return {"$tuple": [encode_value(v) for v in value]}
    if isinstance(value, dict) and type(value) is dict:
        if not all(isinstance(k, str) for k in value):
            raise CheckpointEncodingError("only dicts with str keys can be checkpointed")
        return {"$dict": {k: encode_value(v) for k, v in value.items()}}
    key = _BY_TYPE.get(type(value))
    if key is None:
        raise CheckpointEncodingError(
            f"{type(value).__module__}.{type(value).__qualname__} is not registered for checkpoints "
            "(osiris_cli.runtime.register_checkpoint_type)")
    return {"$type": key, "$value": encode_value(_REGISTRY[key][1](value))}


def decode_value(data: Any) -> Any:
    """Rebuild a value written by ``encode_value``. Only registered types are constructed."""
    if data is None or isinstance(data, (bool, int, float, str)):
        return data
    if isinstance(data, list):
        return [decode_value(v) for v in data]
    if isinstance(data, dict):
        if set(data) == {"$tuple"}:
            return tuple(decode_value(v) for v in data["$tuple"])
        if set(data) == {"$dict"} and isinstance(data["$dict"], dict):
            return {k: decode_value(v) for k, v in data["$dict"].items()}
        if set(data) == {"$type", "$value"}:
            entry = _REGISTRY.get(data["$type"])
            if entry is None:
                raise CheckpointEncodingError(f"checkpoint names an unregistered type {data['$type']!r}")
            return entry[2](decode_value(data["$value"]))
    raise CheckpointEncodingError(f"malformed checkpoint value: {str(data)[:80]}")


def encode_response_type(cls: type) -> str:
    for name, builtin in _BUILTIN_RESPONSE_TYPES.items():
        if cls is builtin:
            return name
    key = _BY_TYPE.get(cls)
    if key is None:
        raise CheckpointEncodingError(f"response type {cls.__qualname__} is not registered for checkpoints")
    return key


def decode_response_type(name: str) -> type:
    if name in _BUILTIN_RESPONSE_TYPES:
        return _BUILTIN_RESPONSE_TYPES[name]
    entry = _REGISTRY.get(name)
    if entry is None:
        raise CheckpointEncodingError(f"checkpoint names an unregistered response type {name!r}")
    return entry[0]


register_checkpoint_type(Content, encode=lambda c: c.to_dict(), decode=lambda d: Content.from_dict(d),
                         name="osiris.runtime:Content")
register_checkpoint_type(Message, encode=lambda m: m.to_dict(), decode=lambda d: Message.from_dict(d),
                         name="osiris.runtime:Message")
register_checkpoint_type(UsageDetails, name="osiris.runtime:UsageDetails")


def _encode_agent_response(r: AgentResponse) -> Dict[str, Any]:
    return {"messages": list(r.messages), "agent_name": r.agent_name, "run_id": r.run_id, "usage": r.usage,
            "finish_reason": r.finish_reason, "model_id": r.model_id, "status": r.status,
            "governance": json.loads(canonical_json(r.governance))}


def _decode_agent_response(d: Dict[str, Any]) -> AgentResponse:
    return AgentResponse(messages=d["messages"], agent_name=d["agent_name"], run_id=d["run_id"], usage=d["usage"],
                         finish_reason=d["finish_reason"], model_id=d["model_id"], status=d["status"],
                         governance=d["governance"])


register_checkpoint_type(AgentResponse, encode=_encode_agent_response, decode=_decode_agent_response,
                         name="osiris.runtime:AgentResponse")


# ── the record ──────────────────────────────────────────────────────────────────────────────

@dataclass
class WorkflowCheckpoint:
    """Everything a run needs to continue after superstep ``superstep``. Values are encoded.

    ``checkpoint_id`` is set by the storage when saved (for file storage, the record hash);
    ``previous_checkpoint_id`` is the checkpoint this run continued from, if any."""

    workflow_name: str
    graph_signature: str
    run_id: str
    superstep: int
    messages: List[Dict[str, Any]] = field(default_factory=list)
    state: Dict[str, Any] = field(default_factory=dict)
    executor_states: Dict[str, Any] = field(default_factory=dict)
    edge_state: Dict[str, Any] = field(default_factory=dict)
    pending_requests: List[Dict[str, Any]] = field(default_factory=list)
    previous_checkpoint_id: Optional[str] = None
    checkpoint_id: str = ""
    created_at: str = ""

    def body(self) -> Dict[str, Any]:
        out = dataclasses.asdict(self)
        out.pop("checkpoint_id")
        return out

    @classmethod
    def from_body(cls, body: Dict[str, Any], checkpoint_id: str) -> "WorkflowCheckpoint":
        names = {f.name for f in dataclasses.fields(cls)} - {"checkpoint_id"}
        if set(body) != names:
            raise CheckpointIntegrityError(f"checkpoint {checkpoint_id[:16]} has unexpected fields")
        return cls(checkpoint_id=checkpoint_id, **body)


class CheckpointStorage(ABC):
    @abstractmethod
    def save(self, checkpoint: WorkflowCheckpoint) -> str:
        """Store ``checkpoint``; return and set its id."""

    @abstractmethod
    def load(self, checkpoint_id: str) -> WorkflowCheckpoint:
        """The checkpoint with this id, or CheckpointError."""

    @abstractmethod
    def list_checkpoints(self, workflow_name: str) -> List[WorkflowCheckpoint]:
        """This workflow's checkpoints, oldest first."""

    def latest(self, workflow_name: str, run_id: Optional[str] = None) -> Optional[WorkflowCheckpoint]:
        found = [c for c in self.list_checkpoints(workflow_name) if run_id is None or c.run_id == run_id]
        return found[-1] if found else None


def _stamp(checkpoint: WorkflowCheckpoint) -> None:
    if not checkpoint.created_at:
        checkpoint.created_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class InMemoryCheckpointStorage(CheckpointStorage):
    """For tests and runs that only need to survive within one process."""

    def __init__(self) -> None:
        self._items: List[WorkflowCheckpoint] = []

    def save(self, checkpoint: WorkflowCheckpoint) -> str:
        _stamp(checkpoint)
        body = checkpoint.body()
        checkpoint.checkpoint_id = hashlib.sha256(
            (str(len(self._items)) + canonical_json(body)).encode("utf-8")).hexdigest()
        self._items.append(WorkflowCheckpoint.from_body(json.loads(canonical_json(body)), checkpoint.checkpoint_id))
        return checkpoint.checkpoint_id

    def load(self, checkpoint_id: str) -> WorkflowCheckpoint:
        for item in self._items:
            if item.checkpoint_id == checkpoint_id:
                return WorkflowCheckpoint.from_body(json.loads(canonical_json(item.body())), checkpoint_id)
        raise CheckpointError(f"no checkpoint {checkpoint_id[:16]}")

    def list_checkpoints(self, workflow_name: str) -> List[WorkflowCheckpoint]:
        return [WorkflowCheckpoint.from_body(json.loads(canonical_json(c.body())), c.checkpoint_id)
                for c in self._items if c.workflow_name == workflow_name]


class FileCheckpointStorage(CheckpointStorage):
    """One hash-chained JSONL file per workflow name in ``directory`` (created if missing).

    Each line is ``{"schema", "seq", "prev", "checkpoint", "hash"}`` with
    ``hash = sha256(prev + canonical_json(checkpoint))``; the hash is the checkpoint id. The caller
    chooses the directory: checkpoints are resumable run state, not a second evidence ledger."""

    def __init__(self, directory: "os.PathLike[str] | str") -> None:
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)

    def _path(self, workflow_name: str) -> Path:
        if not _NAME_RE.match(workflow_name):
            raise CheckpointError(f"workflow name {workflow_name!r} is not usable as a checkpoint file name")
        path = (self.directory / f"{workflow_name}.jsonl").resolve()
        if path.parent != self.directory:
            raise CheckpointError("checkpoint file would fall outside the checkpoint directory")
        return path

    @staticmethod
    def _read(path: Path) -> List[Tuple[Dict[str, Any], str]]:
        out: List[Tuple[Dict[str, Any], str]] = []
        if not path.exists():
            return out
        prev = GENESIS
        with open(path, encoding="utf-8") as fh:
            for seq, line in enumerate(fh):
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except ValueError as exc:
                    raise CheckpointIntegrityError(f"{path.name} line {seq + 1} is not JSON") from exc
                body = record.get("checkpoint")
                expected = hashlib.sha256((prev + canonical_json(body)).encode("utf-8")).hexdigest()
                if record.get("schema") != CHECKPOINT_SCHEMA or record.get("seq") != seq \
                        or record.get("prev") != prev or record.get("hash") != expected:
                    raise CheckpointIntegrityError(f"{path.name} line {seq + 1} breaks the checkpoint hash chain")
                out.append((body, expected))
                prev = expected
        return out

    def save(self, checkpoint: WorkflowCheckpoint) -> str:
        _stamp(checkpoint)
        path = self._path(checkpoint.workflow_name)
        existing = self._read(path)
        prev = existing[-1][1] if existing else GENESIS
        body = json.loads(canonical_json(checkpoint.body()))
        digest = hashlib.sha256((prev + canonical_json(body)).encode("utf-8")).hexdigest()
        record = {"schema": CHECKPOINT_SCHEMA, "seq": len(existing), "prev": prev, "checkpoint": body, "hash": digest}
        with open(path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(record, sort_keys=True, ensure_ascii=False, separators=(",", ":")) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        checkpoint.checkpoint_id = digest
        return digest

    def load(self, checkpoint_id: str) -> WorkflowCheckpoint:
        for path in sorted(self.directory.glob("*.jsonl")):
            for body, digest in self._read(path):
                if digest == checkpoint_id:
                    return WorkflowCheckpoint.from_body(body, digest)
        raise CheckpointError(f"no checkpoint {checkpoint_id[:16]} in {self.directory}")

    def list_checkpoints(self, workflow_name: str) -> List[WorkflowCheckpoint]:
        return [WorkflowCheckpoint.from_body(body, digest) for body, digest in self._read(self._path(workflow_name))]

    def verify(self, workflow_name: str) -> int:
        """Number of checkpoints in this workflow's file; raises CheckpointIntegrityError if tampered."""
        return len(self._read(self._path(workflow_name)))


def registered_type_names() -> List[str]:
    return sorted(_REGISTRY)


def response_type_ok(value: Any, expected: Type[Any]) -> bool:
    """``isinstance`` without bool passing for int/float, so an approval cannot arrive as ``1``
    and a number cannot arrive as ``True``."""
    if expected is bool:
        return value is True or value is False
    if isinstance(value, bool):
        return False
    return isinstance(value, expected)
