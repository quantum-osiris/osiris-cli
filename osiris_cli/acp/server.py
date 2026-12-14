"""ACP stdio server: JSON-RPC dispatch over OSIRIS tools and editor sessions.

Grounded in the in-repo ``osiris.mcp`` protocol for the tool methods; the ``session/*``
methods implement the editor Agent Client Protocol shape. The server writes only
JSON-RPC frames to the output stream; every diagnostic goes through ``log`` (stderr by
default), so stdout stays pure protocol. No network access happens here.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import sys
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, TextIO, Tuple

from .protocol import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    JsonRpcError,
    JsonRpcProtocolError,
    make_error,
    make_notification,
    make_result,
    read_message,
    write_message,
)
from .session import Session, SessionManager
from .toolset import select_toolsets

ToolHandler = Callable[..., Any]
PromptHandler = Callable[[Session, str], str]
ApprovalResponder = Callable[[str, Dict[str, Any]], str]
Notifier = Callable[[Dict[str, Any]], None]

# ACP ``ProtocolVersion`` is an integer (uint16) in the official v1 schema; hosts built on
# the Rust ``agent-client-protocol`` crate reject a string here before any session starts.
ACP_PROTOCOL_VERSION = 1

APPROVAL_ONCE = "allow_once"
APPROVAL_SESSION = "allow_session"
APPROVAL_ALWAYS = "allow_always"
APPROVAL_DENY = "deny"
APPROVAL_OPTIONS = (APPROVAL_ONCE, APPROVAL_SESSION, APPROVAL_ALWAYS, APPROVAL_DENY)


class ToolInvocationError(Exception):
    """Raised when a tool handler fails; surfaced to the peer as ``isError`` content."""


@dataclass
class ACPTool:
    """An editor-exposed tool: descriptor plus a callable that runs it."""

    name: str
    description: str
    input_schema: Dict[str, Any]
    handler: ToolHandler
    toolset: str = "file"
    approval_mode: str = "never"  # "never" | "ask"
    wants_cwd: bool = False

    def descriptor(self) -> Dict[str, Any]:
        return {"name": self.name, "description": self.description, "inputSchema": self.input_schema}

    @classmethod
    def from_function_tool(cls, ft: Any, *, toolset: str = "file") -> "ACPTool":
        """Adapt an ``osiris_cli.runtime.FunctionTool`` into an ACP tool."""
        func = ft.func

        def _run(arguments: Dict[str, Any], **kw: Any) -> Any:
            from pathlib import Path
            from .tools import _resolve_within
            args = ft.validate_arguments(arguments)
            cwd = kw.get("cwd")
            for p_name in getattr(ft, "path_params", ()) or ():
                val = args.get(p_name)
                if isinstance(val, str):
                    _resolve_within(cwd, val)
                elif isinstance(val, Path):
                    _resolve_within(cwd, str(val))
            if inspect.iscoroutinefunction(func):
                return asyncio.run(func(**args))
            return func(**args)

        approval_mode = "ask" if getattr(ft, "approval_mode", "never") not in ("never", "never_require") else "never"
        wants_cwd = bool(getattr(ft, "path_params", ()) or ())
        return cls(
            name=ft.name,
            description=ft.description,
            input_schema=dict(getattr(ft, "parameters", {}) or {}),
            handler=_run,
            toolset=toolset,
            approval_mode=approval_mode,
            wants_cwd=wants_cwd,
        )


class ACPServer:
    """Dispatches JSON-RPC 2.0 requests for an editor ACP host."""

    protocol_version = ACP_PROTOCOL_VERSION
    server_name = "osiris"
    server_version = "6.2.5"

    def __init__(
        self,
        tools: Iterable[ACPTool],
        *,
        platform_toolsets: Optional[Sequence[str]] = None,
        disabled_toolsets: Optional[Sequence[str]] = None,
        prompt_handler: Optional[PromptHandler] = None,
        approval_responder: Optional[ApprovalResponder] = None,
        approvals_timeout_s: float = 300.0,
        log: Optional[Callable[[str], None]] = None,
        notify: Optional[Notifier] = None,
    ) -> None:
        self.enabled_toolsets: Tuple[str, ...] = select_toolsets(
            platform_toolsets=platform_toolsets, disabled_toolsets=disabled_toolsets
        )
        self._all_tools: Dict[str, ACPTool] = {}
        for tool in tools:
            if tool.name in self._all_tools:
                raise ValueError(f"duplicate tool name {tool.name!r}")
            self._all_tools[tool.name] = tool
        self.sessions = SessionManager()
        self.prompt_handler = prompt_handler
        self.approval_responder = approval_responder
        self.approvals_timeout_s = float(approvals_timeout_s)
        self._log = log or (lambda line: print(line, file=sys.stderr, flush=True))
        # Outbound notifications (``session/update``). ``serve_forever`` points this at the
        # output stream when no notifier was supplied.
        self._notify: Optional[Notifier] = notify
        self._session_allow: set = set()
        self._always_allow: set = set()

    # -- catalog ---------------------------------------------------------

    def list_tools(self) -> List[ACPTool]:
        enabled = set(self.enabled_toolsets)
        return [t for t in self._all_tools.values() if t.toolset in enabled]

    # -- dispatch --------------------------------------------------------

    def handle(self, message: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        method = message.get("method")
        req_id = message.get("id")
        params = message.get("params") or {}
        is_notification = "id" not in message
        if not isinstance(method, str):
            if is_notification:
                return None
            return make_error(req_id, INVALID_PARAMS, "missing method")
        try:
            result = self._dispatch(method, params)
        except JsonRpcError as exc:
            if is_notification:
                return None
            return make_error(req_id, exc.code, exc.message, exc.data)
        except Exception as exc:  # noqa: BLE001 - fail closed, report to peer
            if is_notification:
                return None
            return make_error(req_id, INTERNAL_ERROR, f"{type(exc).__name__}: {exc}")
        if is_notification:
            return None
        return make_result(req_id, result)

    def _dispatch(self, method: str, params: Dict[str, Any]) -> Any:
        if method == "initialize":
            return {
                # ACP v1 fields (InitializeResponse). Only version 1 is implemented, so it is
                # returned whatever the client requested; the client decides whether to proceed.
                "protocolVersion": self.protocol_version,
                "agentCapabilities": {
                    "loadSession": False,
                    "promptCapabilities": {"image": False, "audio": False, "embeddedContext": False},
                },
                "authMethods": [],
                "agentInfo": {"name": self.server_name, "version": self.server_version},
                # Original fields, kept for existing callers; ACP clients ignore unknown keys.
                "serverInfo": {"name": self.server_name, "version": self.server_version},
                "capabilities": {
                    "tools": {"listChanged": False},
                    "session": {"prompt": True, "cancel": True},
                },
            }
        if method == "ping":
            return {"status": "pong"}
        if method == "tools/list":
            return {"tools": [t.descriptor() for t in self.list_tools()]}
        if method == "tools/call":
            return self._call_tool(params)
        if method == "session/new":
            return self._new_session(params)
        if method == "session/list":
            return {"sessions": self.sessions.list_all()}
        if method == "session/prompt":
            return self._prompt(params)
        if method == "session/cancel":
            return self._cancel(params)
        if method == "session/close":
            return self._close(params)
        raise JsonRpcError(METHOD_NOT_FOUND, f"unknown method: {method}")

    # -- tools -----------------------------------------------------------

    def _call_tool(self, params: Dict[str, Any]) -> Dict[str, Any]:
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(name, str) or not name:
            raise JsonRpcError(INVALID_PARAMS, "tools/call requires 'name'")
        if not isinstance(arguments, dict):
            raise JsonRpcError(INVALID_PARAMS, "'arguments' must be an object")

        tool = self._all_tools.get(name)
        if tool is None or tool.toolset not in set(self.enabled_toolsets):
            raise JsonRpcError(METHOD_NOT_FOUND, f"unknown or disabled tool: {name}")

        session = self._session_from_params(params)
        if tool.wants_cwd and session is None:
            raise JsonRpcError(INVALID_PARAMS, f"tool {name!r} requires an active 'sessionId'")
        self._maybe_approve(session, tool, arguments)

        try:
            if tool.wants_cwd:
                output = tool.handler(arguments, cwd=session.cwd)  # type: ignore[union-attr]
            else:
                output = tool.handler(arguments)
        except Exception as exc:  # noqa: BLE001 - reported as tool error content
            text = f"Error: {type(exc).__name__}: {exc}"
            return {"content": [{"type": "text", "text": text}], "isError": True}

        if isinstance(output, str):
            text_out = output
        else:
            text_out = json.dumps(output, default=str, ensure_ascii=False)
        return {"content": [{"type": "text", "text": text_out}]}

    # -- sessions --------------------------------------------------------

    def _new_session(self, params: Dict[str, Any]) -> Dict[str, Any]:
        from osiris_cli.code_workspace import location_problem
        cwd = params.get("cwd")
        if not isinstance(cwd, str) or not cwd:
            raise JsonRpcError(INVALID_PARAMS, "session/new requires a 'cwd' string")
        problem = location_problem(cwd)
        if problem is not None:
            raise JsonRpcError(INVALID_PARAMS, f"session/new refused unsafe workspace cwd ({problem})")
        model = params.get("model")
        session = self.sessions.new(cwd=cwd, model=model if isinstance(model, str) else None)
        self._log(f"acp: session {session.session_id} opened at {cwd}")
        return session.to_dict()

    def _prompt(self, params: Dict[str, Any]) -> Dict[str, Any]:
        session = self._session_from_params(params)
        if session is None:
            raise JsonRpcError(INVALID_PARAMS, "session/prompt requires a known 'sessionId'")
        text = _prompt_text(params)
        session.reset_cancel()
        session.record("user", text)
        if self.prompt_handler is None:
            reply = f"[osiris-acp] no model wired; echo: {text}"
        else:
            reply = str(self.prompt_handler(session, text))
        session.record("assistant", reply)
        # ACP clients display only what arrives as ``session/update`` before the response.
        self._send_update(
            session.session_id,
            {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply}},
        )
        return {"stopReason": "end_turn", "text": reply}

    def _send_update(self, session_id: str, update: Dict[str, Any]) -> None:
        if self._notify is None:
            return
        self._notify(make_notification("session/update", {"sessionId": session_id, "update": update}))

    def _cancel(self, params: Dict[str, Any]) -> Dict[str, Any]:
        session = self._session_from_params(params)
        if session is None:
            raise JsonRpcError(INVALID_PARAMS, "session/cancel requires a known 'sessionId'")
        session.cancel()
        return {"cancelled": True}

    def _close(self, params: Dict[str, Any]) -> Dict[str, Any]:
        session_id = params.get("sessionId")
        if not isinstance(session_id, str):
            raise JsonRpcError(INVALID_PARAMS, "session/close requires 'sessionId'")
        closed = self.sessions.close(session_id)
        return {"closed": closed}

    def _session_from_params(self, params: Dict[str, Any]) -> Optional[Session]:
        session_id = params.get("sessionId")
        if isinstance(session_id, str):
            return self.sessions.get(session_id)
        return None

    # -- approvals -------------------------------------------------------

    def _maybe_approve(self, session: Optional[Session], tool: ACPTool, arguments: Dict[str, Any]) -> None:
        if tool.approval_mode == "never":
            return
        if tool.name in self._always_allow:
            return
        if session is not None:
            session_key = (session.session_id, tool.name)
            if session_key in self._session_allow:
                return
        else:
            session_key = None

        decision = self._ask(session, tool, arguments)
        if decision == APPROVAL_ALWAYS:
            self._always_allow.add(tool.name)
        elif decision == APPROVAL_SESSION:
            if session_key is None:
                raise JsonRpcError(INVALID_PARAMS, f"session-scoped approval requires 'sessionId' for tool {tool.name!r}")
            self._session_allow.add(session_key)
        elif decision == APPROVAL_ONCE:
            return
        else:
            raise JsonRpcError(INVALID_PARAMS, f"approval denied for tool {tool.name!r}")

    def _ask(self, session: Optional[Session], tool: ACPTool, arguments: Dict[str, Any]) -> str:
        if self.approval_responder is None:
            return APPROVAL_DENY
        request = {
            "tool": tool.name,
            "description": tool.description,
            "arguments": dict(arguments),
            "options": list(APPROVAL_OPTIONS),
            "sessionId": session.session_id if session is not None else None,
        }
        started = time.monotonic()
        try:
            answer = self.approval_responder(tool.name, request)
        except Exception as exc:  # noqa: BLE001 - timeout/error denies
            self._log(f"acp: approval responder error on {tool.name}: {exc}")
            return APPROVAL_DENY
        if time.monotonic() - started > self.approvals_timeout_s:
            self._log(f"acp: approval timed out for {tool.name}; denying")
            return APPROVAL_DENY
        if answer not in APPROVAL_OPTIONS:
            return APPROVAL_DENY
        return answer

    # -- transport -------------------------------------------------------

    def serve_forever(self, reader: TextIO, writer: TextIO) -> None:
        """Read JSON-RPC messages until EOF, answering each in turn.

        Notifications raised while handling a request are written before its response.
        """
        previous_notify = self._notify
        if previous_notify is None:
            self._notify = lambda message: write_message(writer, message)
        try:
            while True:
                try:
                    message = read_message(reader)
                except JsonRpcProtocolError as exc:
                    write_message(writer, make_error(None, PARSE_ERROR, str(exc)))
                    continue
                if message is None:
                    self._log("acp: input closed; exiting")
                    return
                response = self.handle(message)
                if response is not None:
                    write_message(writer, response)
        finally:
            self._notify = previous_notify


def _prompt_text(params: Dict[str, Any]) -> str:
    """Flatten a ``session/prompt`` request into the text handed to the prompt handler.

    ACP sends ``prompt`` as an array of content blocks; agents must accept ``text`` and
    ``resource_link`` blocks. Embedded ``resource`` text is accepted when present. Other
    block types are refused, since ``initialize`` advertises no image/audio support. The
    original string ``prompt`` and ``messages`` shapes are still accepted.
    """
    prompt = params.get("prompt")
    if isinstance(prompt, list):
        parts: List[str] = []
        for block in prompt:
            if not isinstance(block, dict):
                raise JsonRpcError(INVALID_PARAMS, "prompt content blocks must be objects")
            kind = block.get("type")
            if kind == "text" and isinstance(block.get("text"), str):
                parts.append(block["text"])
            elif kind == "resource_link" and isinstance(block.get("uri"), str):
                parts.append(f"[{block.get('name') or block['uri']}]({block['uri']})")
            elif (
                kind == "resource"
                and isinstance(block.get("resource"), dict)
                and isinstance(block["resource"].get("text"), str)
            ):
                parts.append(block["resource"]["text"])
            else:
                raise JsonRpcError(INVALID_PARAMS, f"unsupported prompt content block: {kind!r}")
        return "\n".join(parts)
    if isinstance(prompt, str):
        return prompt
    if prompt is None and isinstance(params.get("messages"), list):
        return "\n".join(str(m.get("text", "")) for m in params["messages"] if isinstance(m, dict))
    raise JsonRpcError(INVALID_PARAMS, "session/prompt requires 'prompt' content blocks")


def build_server(**kwargs: Any) -> ACPServer:
    """Construct an :class:`ACPServer` from the same keyword arguments it accepts."""
    return ACPServer(**kwargs)
