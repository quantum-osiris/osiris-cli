"""The ACP server for Intelligent Terminal: ``ACPServer`` plus what that host needs.

* prompts run in their own threads, because one OSIRIS process serves every tab;
* ``session/new`` keeps the terminal's tool server and accepts any directory (the terminal sends
  Windows paths); nothing is read from a directory until the pane reports a project;
* the model picker lists ``auto`` and the installed local models.
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Dict, List, Optional, TextIO, Tuple

from ..protocol import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    PARSE_ERROR,
    JsonRpcError,
    JsonRpcProtocolError,
    make_error,
    read_message,
    write_message,
)
from ..server import ACPServer, _prompt_text
from . import mcp_client, routing
from .engine import Emitter, TerminalState, TurnEngine


class _Updates(Emitter):
    def __init__(self, send: Callable[[Dict[str, Any]], None]) -> None:
        self._send, self._lookups = send, 0

    @staticmethod
    def _text(text: str) -> Dict[str, Any]:
        return {"type": "text", "text": text}

    def message(self, text: str) -> None:
        self._send({"sessionUpdate": "agent_message_chunk", "content": self._text(text)})

    def thought(self, text: str) -> None:
        self._send({"sessionUpdate": "agent_thought_chunk", "content": self._text(text)})

    def plan(self, entries: List[Tuple[str, str]]) -> None:
        self._send({"sessionUpdate": "plan", "entries": [
            {"content": content, "priority": "medium", "status": status} for content, status in entries]})

    def lookup(self, command: str, output: str) -> None:
        self._lookups += 1
        self._send({"sessionUpdate": "tool_call", "toolCallId": f"look-{id(self):x}-{self._lookups}", "title": command,
                    "kind": "read", "status": "completed",
                    "content": [{"type": "content", "content": self._text(output)}]})


class TerminalServer(ACPServer):
    server_name = "osiris-terminal"

    def __init__(self, engine: Optional[TurnEngine] = None, *,
                 models: Callable[[], List[str]] = routing.installed_models,
                 mcp_for: Callable[[Any], Any] = mcp_client.client_for, **kwargs: Any) -> None:
        super().__init__((), **kwargs)
        self.engine = engine or TurnEngine(log=self._log)
        self._models, self._mcp_for = models, mcp_for
        self._state: Dict[str, TerminalState] = {}

    # -- protocol ---------------------------------------------------------

    def _dispatch(self, method: str, params: Dict[str, Any]) -> Any:
        if method == "initialize":
            result = super()._dispatch(method, params)
            result["agentCapabilities"]["mcpCapabilities"] = {"http": True, "sse": False}
            return result
        if method == "session/set_model":
            self._set_model(params, params.get("modelId"))
            return {}
        if method == "session/set_config_option":
            if params.get("configId") != "model":
                raise JsonRpcError(INVALID_PARAMS, "the only option is 'model'")
            return {"configOptions": [self._model_option(self._set_model(params, params.get("value")))]}
        return super()._dispatch(method, params)

    def _new_session(self, params: Dict[str, Any]) -> Dict[str, Any]:
        cwd = params.get("cwd")
        session = self.sessions.new(cwd=cwd if isinstance(cwd, str) else "")
        state = TerminalState()
        try:
            state.mcp = self._mcp_for(params.get("mcpServers"))
        except mcp_client.McpError as exc:
            self._log(f"terminal: {exc}")
        self._state[session.session_id] = state
        if state.mcp is None:
            self._log("terminal: session opened without a tool server; commands will be shown, not queued")
        else:  # connect now, so the first command does not wait for it
            threading.Thread(target=self._connect, args=(state.mcp,), daemon=True).start()
        option = self._model_option(routing.AUTO)
        # The same choice in ACP's two forms: hosts read one or the other.
        models = [{"modelId": o["value"], "name": o["name"]} for o in option["options"]]
        return {"sessionId": session.session_id, "configOptions": [option],
                "models": {"currentModelId": routing.AUTO, "availableModels": models}}

    def _connect(self, client: Any) -> None:
        try:
            client.connect()
            self._log(f"terminal: session opened with tools: {', '.join(sorted(client.tools))}")
        except mcp_client.McpError as exc:
            self._log(f"terminal: session opened, but {exc}")

    def _model_option(self, current: str) -> Dict[str, Any]:
        options = [{"value": routing.AUTO, "name": "Auto", "description": "OSIRIS picks the local model for each request"}]
        options += [{"value": n, "name": n} for n in sorted(self._models())]
        return {"id": "model", "name": "Model", "category": "model", "type": "select", "currentValue": current,
                "options": options}

    def _set_model(self, params: Dict[str, Any], model: Any) -> str:
        state = self._state.get(str(params.get("sessionId")))
        if state is None or not isinstance(model, str):
            raise JsonRpcError(INVALID_PARAMS, "choosing a model requires a known 'sessionId' and a model")
        if model != routing.AUTO and model not in self._models():
            raise JsonRpcError(INVALID_PARAMS, "that model is not installed")
        state.model = model
        return model

    def _prompt(self, params: Dict[str, Any]) -> Dict[str, Any]:
        session = self._session_from_params(params)
        state = self._state.get(session.session_id) if session is not None else None
        if session is None or state is None:
            raise JsonRpcError(INVALID_PARAMS, "session/prompt requires a known 'sessionId'")
        text = _prompt_text(params)
        updates = _Updates(lambda update: self._send_update(session.session_id, update))
        with state.lock:
            return {"stopReason": self.engine.run(state, text, updates, lambda: session.cancelled)}

    def _close(self, params: Dict[str, Any]) -> Dict[str, Any]:
        session = self._session_from_params(params)
        if session is not None:
            session.cancel()
            self._forget(session.session_id)
        return super()._close(params)

    def _forget(self, session_id: str) -> None:
        state = self._state.pop(session_id, None)
        if state is not None and state.mcp is not None:
            state.mcp.close()

    # -- transport --------------------------------------------------------

    def serve_forever(self, reader: TextIO, writer: TextIO) -> None:
        write_lock = threading.Lock()

        def send(message: Dict[str, Any]) -> None:
            with write_lock:
                try:
                    write_message(writer, message)
                except (OSError, ValueError):  # the terminal went away
                    pass

        self._notify = send

        def prompt(message: Dict[str, Any]) -> None:
            try:
                response = self.handle(message)
            except Exception as exc:  # noqa: BLE001 - the host must always get an answer
                response = make_error(message.get("id"), INTERNAL_ERROR, type(exc).__name__)
            if response is not None:
                send(response)

        while True:
            try:
                message = read_message(reader)
            except JsonRpcProtocolError as exc:
                send(make_error(None, PARSE_ERROR, str(exc)))
                continue
            if message is None:
                break
            params = message.get("params") if isinstance(message.get("params"), dict) else {}
            if message.get("method") == "session/prompt":
                session = self._session_from_params(params)
                # Reset here, in reading order, so a cancel sent right after the prompt is not lost.
                if session is not None:
                    session.reset_cancel()
                threading.Thread(target=prompt, args=(message,), daemon=True).start()
            elif "method" in message:
                prompt(message)
        self._log("terminal: input closed; exiting")
        for session_id in list(self._state):
            session = self.sessions.get(session_id)
            if session is not None:
                session.cancel()
            self._forget(session_id)

