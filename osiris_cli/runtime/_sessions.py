# Portions adapted from microsoft/agent-framework@567e4d458b59b83ac9b19088a43a2853094c6df1
# python/packages/core/agent_framework/_sessions.py (AgentSession, HistoryProvider and
# ContextProvider: conversation state that outlives one run, and hooks that add context before a
# run and observe it after). MIT License, Copyright (c) Microsoft Corporation.
# See THIRD_PARTY_NOTICES.md and PORT_MAP.md.
"""Sessions: conversation history across runs, and providers of extra context.

``FileHistoryProvider`` keeps each session as an append-only, SHA-256 hash-chained JSONL file in a
directory the caller names. It holds conversation state only. Run provenance stays in the canonical
task ledger (``$OSIRIS_HOME/tasks/task_runs.jsonl``); this module never writes under
``$OSIRIS_HOME`` unless told to.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union

from ._types import Message, canonical_json

SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
HISTORY_SCHEMA = "osiris.runtime.history.v1"
_GENESIS = "0" * 64


class HistoryIntegrityError(RuntimeError):
    """A session history file does not verify; it is not used."""


class HistoryProvider(ABC):
    @abstractmethod
    async def get_messages(self, session_id: str) -> List[Message]:
        """Every message stored for ``session_id``, oldest first."""

    @abstractmethod
    async def add_messages(self, session_id: str, messages: Sequence[Message]) -> int:
        """Append ``messages``; return how many were stored."""


class InMemoryHistoryProvider(HistoryProvider):
    def __init__(self) -> None:
        self._store: Dict[str, List[Message]] = {}

    async def get_messages(self, session_id: str) -> List[Message]:
        return list(self._store.get(session_id, []))

    async def add_messages(self, session_id: str, messages: Sequence[Message]) -> int:
        self._store.setdefault(session_id, []).extend(messages)
        return len(messages)


class FileHistoryProvider(HistoryProvider):
    """One hash-chained JSONL file per session under ``directory``.

    Each line is ``{"schema", "seq", "prev", "message", "hash"}`` with
    ``hash = sha256(prev + canonical_json(message))``. Reading verifies the whole chain and raises
    ``HistoryIntegrityError`` on any break, so an edited history is never fed to a model."""

    def __init__(self, directory: Union[str, "os.PathLike[str]"]) -> None:
        self.directory = Path(directory).resolve()
        self._lock = threading.Lock()

    def path_for(self, session_id: str) -> Path:
        if not SESSION_ID_RE.match(session_id):
            raise ValueError(f"session id {session_id!r} must match {SESSION_ID_RE.pattern}")
        path = (self.directory / f"{session_id}.jsonl").resolve()
        if not path.is_relative_to(self.directory):
            raise ValueError("session history path resolves outside its directory")
        return path

    def _read(self, session_id: str) -> List[Dict[str, Any]]:
        path = self.path_for(session_id)
        if not path.exists():
            return []
        entries: List[Dict[str, Any]] = []
        prev = _GENESIS
        with open(path, encoding="utf-8") as f:
            for n, line in enumerate(f):
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                except ValueError as exc:
                    raise HistoryIntegrityError(f"{path}: line {n + 1} is not JSON ({exc})") from None
                expected = hashlib.sha256((prev + canonical_json(entry.get("message"))).encode("utf-8")).hexdigest()
                if entry.get("schema") != HISTORY_SCHEMA or entry.get("seq") != len(entries) \
                        or entry.get("prev") != prev or entry.get("hash") != expected:
                    raise HistoryIntegrityError(f"{path}: chain breaks at line {n + 1}")
                entries.append(entry)
                prev = expected
        return entries

    def _get(self, session_id: str) -> List[Message]:
        return [Message.from_dict(e["message"]) for e in self._read(session_id)]

    def _add(self, session_id: str, messages: Sequence[Message]) -> int:
        with self._lock:
            entries = self._read(session_id)
            prev = entries[-1]["hash"] if entries else _GENESIS
            seq = len(entries)
            self.directory.mkdir(parents=True, exist_ok=True)
            with open(self.path_for(session_id), "a", encoding="utf-8", newline="\n") as f:
                for m in messages:
                    body = m.to_dict()
                    digest = hashlib.sha256((prev + canonical_json(body)).encode("utf-8")).hexdigest()
                    f.write(json.dumps({"schema": HISTORY_SCHEMA, "seq": seq, "prev": prev, "message": body,
                                        "hash": digest}, sort_keys=True, ensure_ascii=False) + "\n")
                    prev, seq = digest, seq + 1
                f.flush()
                os.fsync(f.fileno())
        return len(messages)

    async def get_messages(self, session_id: str) -> List[Message]:
        return self._get(session_id)

    async def add_messages(self, session_id: str, messages: Sequence[Message]) -> int:
        return self._add(session_id, messages)


@dataclass
class ContextAdditions:
    """What a context provider adds to one run: system instructions and/or messages placed before
    the caller's input."""

    instructions: List[str] = field(default_factory=list)
    messages: List[Message] = field(default_factory=list)


class ContextProvider(ABC):
    @abstractmethod
    async def before_run(self, session: Optional["AgentSession"], messages: Sequence[Message]) -> ContextAdditions:
        """Context to add before the model sees ``messages``."""

    @abstractmethod
    async def after_run(self, session: Optional["AgentSession"], request: Sequence[Message],
                        response: Any) -> int:
        """Observe a finished run; return how many items were recorded (0 when nothing was)."""


class AgentSession:
    """Conversation state shared by successive runs: an id, a history provider and a state dict."""

    def __init__(self, session_id: Optional[str] = None, *, history: Optional[HistoryProvider] = None,
                 state: Optional[Dict[str, Any]] = None) -> None:
        self.session_id = session_id or uuid.uuid4().hex
        if not SESSION_ID_RE.match(self.session_id):
            raise ValueError(f"session id {self.session_id!r} must match {SESSION_ID_RE.pattern}")
        self.history: HistoryProvider = history or InMemoryHistoryProvider()
        self.state: Dict[str, Any] = dict(state or {})

    def __repr__(self) -> str:
        return f"AgentSession({self.session_id!r}, history={type(self.history).__name__})"
