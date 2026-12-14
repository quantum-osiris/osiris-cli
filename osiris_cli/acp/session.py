"""In-memory ACP sessions: identity, working directory, model and cancel state.

ACP binds the editor's working directory to the session so file and terminal tools run
relative to the workspace, not the server process cwd. Sessions are process-local; a
later increment can persist history to the canonical task ledger.
"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Dict, List, Optional


@dataclass
class Session:
    """One ACP conversation bound to a working directory and model."""

    session_id: str
    cwd: str
    model: Optional[str] = None
    history: List[Dict[str, str]] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    _cancel: threading.Event = field(default_factory=threading.Event, repr=False)

    def record(self, role: str, text: str) -> None:
        self.history.append({"role": role, "text": text})

    def cancel(self) -> None:
        self._cancel.set()

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def reset_cancel(self) -> None:
        self._cancel.clear()

    def to_dict(self) -> Dict[str, Optional[str]]:
        return {"sessionId": self.session_id, "cwd": self.cwd, "model": self.model}


class SessionManager:
    """Create, look up and retire sessions by id."""

    def __init__(self) -> None:
        self._sessions: Dict[str, Session] = {}
        self._lock = threading.Lock()

    def new(self, *, cwd: str, model: Optional[str] = None) -> Session:
        session = Session(session_id=str(uuid.uuid4()), cwd=cwd, model=model)
        with self._lock:
            self._sessions[session.session_id] = session
        return session

    def get(self, session_id: str) -> Optional[Session]:
        with self._lock:
            return self._sessions.get(session_id)

    def require(self, session_id: str) -> Session:
        session = self.get(session_id)
        if session is None:
            raise KeyError(session_id)
        return session

    def close(self, session_id: str) -> bool:
        with self._lock:
            return self._sessions.pop(session_id, None) is not None

    def __len__(self) -> int:
        with self._lock:
            return len(self._sessions)

    def list_all(self) -> List[Dict[str, Optional[str]]]:
        with self._lock:
            return [s.to_dict() for s in self._sessions.values()]
