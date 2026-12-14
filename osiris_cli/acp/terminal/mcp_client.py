"""Client for the tool server Intelligent Terminal gives each session.

The terminal's tools (send a command to the pane, ask the operator something, open a workspace)
live in an MCP server named in ``session/new``. It listens on *Windows* loopback, which WSL's NAT
network cannot reach, so from WSL the requests go through Windows' own ``curl.exe``. The bearer
token is passed on standard input: never on a command line, never in a log.
"""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

PROTOCOL = "2025-06-18"
WINDOWS_CURL = "/mnt/c/Windows/System32/curl.exe"
MAX_BODY = 4 * 1024 * 1024


class McpError(RuntimeError):
    """The terminal's tool server refused or could not be reached. Never carries the token."""


class Cancelled(RuntimeError):
    """The operator cancelled the turn while a tool call was waiting."""


def in_wsl() -> bool:
    return bool(os.environ.get("WSL_DISTRO_NAME")) or os.path.exists("/proc/sys/fs/binfmt_misc/WSLInterop")


def _loopback(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme == "http" and (parts.hostname or "") in ("127.0.0.1", "localhost", "::1") \
        and parts.username is None


def _curl_quote(value: str) -> str:
    out = value.replace("\\", "\\\\").replace('"', '\\"')
    return '"' + out.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t") + '"'


def _parse_http(raw: bytes) -> Tuple[int, Dict[str, str], bytes]:
    """Status, headers (lower-case names) and body of the last response in ``curl -i`` output."""
    while True:
        head, sep, body = raw.partition(b"\r\n\r\n")
        if not sep:
            raise McpError("the terminal's tool server sent an unreadable response")
        lines = head.decode("latin-1").split("\r\n")
        m = re.match(r"HTTP/[\d.]+ (\d{3})", lines[0])
        if not m:
            raise McpError("the terminal's tool server sent an unreadable response")
        status = int(m.group(1))
        if status == 100:  # "continue": the real response follows
            raw = body
            continue
        headers = {}
        for line in lines[1:]:
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
        return status, headers, body


def _messages(content_type: str, body: bytes) -> List[Dict[str, Any]]:
    text = body.decode("utf-8", "replace")
    docs: List[str] = []
    if "text/event-stream" in content_type:
        for event in re.split(r"\r?\n\r?\n", text):
            data = [ln[5:].lstrip() for ln in event.splitlines() if ln.startswith("data:")]
            if data:
                docs.append("\n".join(data))
    elif text.strip():
        docs.append(text)
    out: List[Dict[str, Any]] = []
    for doc in docs:
        try:
            value = json.loads(doc)
        except ValueError:
            continue
        out.extend(v for v in (value if isinstance(value, list) else [value]) if isinstance(v, dict))
    return out


class _Http:
    """Streamable-HTTP MCP: one POST per message."""

    def __init__(self, url: str, headers: Dict[str, str], *, curl: Optional[str] = None) -> None:
        if not _loopback(url):
            raise McpError("the terminal's tool server is not on this machine; not connecting")
        self.url, self.headers, self.curl = url, dict(headers), curl
        self.mcp_session: Optional[str] = None
        self.protocol: Optional[str] = None

    def send(self, message: Dict[str, Any], timeout: float, cancelled: Callable[[], bool]) -> List[Dict[str, Any]]:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", **self.headers}
        if self.mcp_session:
            headers["Mcp-Session-Id"] = self.mcp_session
        if self.protocol:
            headers["MCP-Protocol-Version"] = self.protocol
        if any("\n" in v or "\r" in v for v in headers.values()):
            raise McpError("the terminal sent a malformed header for its tool server")
        # ASCII JSON: Windows curl must not re-encode it.
        body = json.dumps(message, ensure_ascii=True)
        post = self._curl if self.curl else self._urllib
        status, got, data = post(headers, body, timeout, cancelled)
        if got.get("mcp-session-id"):
            self.mcp_session = got["mcp-session-id"]
        if status >= 400:
            raise McpError(f"the terminal's tool server answered HTTP {status}")
        return _messages(got.get("content-type", ""), data)

    def _curl(self, headers: Dict[str, str], body: str, timeout: float,
              cancelled: Callable[[], bool]) -> Tuple[int, Dict[str, str], bytes]:
        config = [f"url = {_curl_quote(self.url)}", "silent", "include", "http1.1", 'noproxy = "*"',
                  f"max-time = {max(1, int(timeout))}", "max-filesize = %d" % MAX_BODY,
                  f"data-raw = {_curl_quote(body)}"]
        config += [f"header = {_curl_quote(f'{k}: {v}')}" for k, v in headers.items()]
        config.append('header = "Expect:"')
        try:  # -q first: ignore any curlrc
            proc = subprocess.Popen([str(self.curl), "-q", "-K", "-"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, cwd=os.sep)
        except OSError as exc:
            raise McpError(f"could not start Windows curl ({exc.strerror or 'error'})") from None
        done: "queue.Queue[bytes]" = queue.Queue()
        threading.Thread(target=lambda: done.put(proc.communicate("\n".join(config).encode("ascii", "replace"))[0]),
                         daemon=True).start()
        deadline = time.monotonic() + timeout + 5
        while True:
            try:
                raw = done.get(timeout=0.2)
                break
            except queue.Empty:
                if cancelled() or time.monotonic() > deadline:
                    proc.kill()
                    if cancelled():
                        raise Cancelled() from None
                    raise McpError("the terminal's tool server did not answer in time") from None
        if proc.returncode:
            what = {7: "refused the connection", 28: "did not answer in time"}.get(
                proc.returncode, f"could not be reached (curl exit {proc.returncode})")
            raise McpError(f"the terminal's tool server {what}")
        return _parse_http(raw)

    def _urllib(self, headers: Dict[str, str], body: str, timeout: float,
                cancelled: Callable[[], bool]) -> Tuple[int, Dict[str, str], bytes]:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(self.url, body.encode("ascii"), headers, method="POST")
        done: "queue.Queue[Any]" = queue.Queue()

        def work() -> None:
            try:
                with opener.open(req, timeout=timeout) as r:
                    done.put((r.status, {k.lower(): v for k, v in r.headers.items()}, r.read(MAX_BODY)))
            except urllib.error.HTTPError as exc:
                done.put((exc.code, {}, b""))
            except (OSError, ValueError) as exc:
                done.put(McpError(f"the terminal's tool server could not be reached ({type(exc).__name__})"))

        threading.Thread(target=work, daemon=True).start()
        while True:
            try:
                got = done.get(timeout=0.2)
            except queue.Empty:
                if cancelled():
                    raise Cancelled() from None
                continue
            if isinstance(got, McpError):
                raise got
            return got

    def close(self) -> None:
        pass


class _Stdio:
    """MCP over a child process, one JSON message per line. The terminal offers this form to
    agents that do not take HTTP."""

    def __init__(self, command: str, args: List[str], env: Dict[str, str]) -> None:
        m = re.match(r"^([A-Za-z]):[\\/](.*)$", command)
        program = f"/mnt/{m.group(1).lower()}/" + m.group(2).replace("\\", "/") if m and in_wsl() else command
        child_env = {**os.environ, **env}
        if env and in_wsl():  # make the variables visible across the WSL boundary
            names = ":".join(list(env) + [child_env.get("WSLENV", "")]).strip(":")
            child_env["WSLENV"] = names
        try:
            self._proc = subprocess.Popen([program, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                          stderr=subprocess.DEVNULL, env=child_env, cwd=os.sep)
        except OSError as exc:
            raise McpError(f"could not start the terminal's tool server ({exc.strerror or 'error'})") from None
        self._inbox: "queue.Queue[Optional[Dict[str, Any]]]" = queue.Queue()
        self.protocol: Optional[str] = None
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        assert self._proc.stdout is not None
        for line in self._proc.stdout:
            for message in _messages("application/json", line):
                self._inbox.put(message)
        self._inbox.put(None)

    def send(self, message: Dict[str, Any], timeout: float, cancelled: Callable[[], bool]) -> List[Dict[str, Any]]:
        assert self._proc.stdin is not None
        try:
            self._proc.stdin.write(json.dumps(message).encode() + b"\n")
            self._proc.stdin.flush()
        except OSError:
            raise McpError("the terminal's tool server stopped") from None
        if "id" not in message:
            return []
        deadline = time.monotonic() + timeout
        while True:
            try:
                got = self._inbox.get(timeout=0.2)
            except queue.Empty:
                if cancelled():
                    raise Cancelled() from None
                if time.monotonic() > deadline:
                    raise McpError("the terminal's tool server did not answer in time") from None
                continue
            if got is None:
                raise McpError("the terminal's tool server stopped")
            if got.get("id") == message["id"] and "method" not in got:
                return [got]

    def close(self) -> None:
        self._proc.kill()


class McpClient:
    def __init__(self, transport: Any) -> None:
        self._transport = transport
        self._next_id = 0
        self._lock = threading.Lock()
        self._connecting = threading.Lock()
        self._tools: Optional[Dict[str, Dict[str, Any]]] = None

    def _rpc(self, method: str, params: Dict[str, Any], *, timeout: float = 15.0,
             cancelled: Callable[[], bool] = lambda: False) -> Dict[str, Any]:
        with self._lock:
            self._next_id += 1
            rid = self._next_id
            replies = self._transport.send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params},
                                           timeout, cancelled)
        for reply in replies:
            if reply.get("id") == rid:
                if "error" in reply:
                    err = reply["error"] if isinstance(reply["error"], dict) else {}
                    raise McpError(str(err.get("message", "error"))[:300])
                result = reply.get("result")
                return result if isinstance(result, dict) else {}
        raise McpError(f"the terminal's tool server did not answer {method}")

    def connect(self) -> None:
        with self._connecting:
            if self._tools is not None:
                return
            info = self._rpc("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                            "clientInfo": {"name": "osiris", "version": "1"}})
            self._transport.protocol = str(info.get("protocolVersion") or PROTOCOL)
            self._transport.send({"jsonrpc": "2.0", "method": "notifications/initialized"}, 15.0, lambda: False)
            tools = self._rpc("tools/list", {}).get("tools")
            self._tools = {t["name"]: t for t in tools or [] if isinstance(t, dict) and isinstance(t.get("name"), str)}

    @property
    def tools(self) -> Dict[str, Dict[str, Any]]:
        return self._tools or {}

    def has(self, name: str) -> bool:
        return name in self.tools

    def call(self, name: str, arguments: Dict[str, Any], *, timeout: float = 60.0,
             cancelled: Callable[[], bool] = lambda: False) -> str:
        """Call one tool and return its text. Arguments its schema does not name are dropped."""
        schema = self.tools.get(name, {}).get("inputSchema") or {}
        known = schema.get("properties") if isinstance(schema, dict) else None
        if isinstance(known, dict) and known:
            arguments = {k: v for k, v in arguments.items() if k in known}
        result = self._rpc("tools/call", {"name": name, "arguments": arguments}, timeout=timeout, cancelled=cancelled)
        blocks = result.get("content") if isinstance(result.get("content"), list) else []
        text = "\n".join(str(b.get("text", "")) for b in blocks if isinstance(b, dict) and b.get("type") == "text")
        if result.get("isError"):
            raise McpError(text[:300] or f"{name} failed")
        return text

    def close(self) -> None:
        self._transport.close()


def _pairs(value: Any) -> Dict[str, str]:
    if isinstance(value, dict):
        return {str(k): str(v) for k, v in value.items()}
    return {str(p["name"]): str(p.get("value", "")) for p in value or [] if isinstance(p, dict) and "name" in p}


def client_for(servers: Any) -> Optional[McpClient]:
    """A client for the first usable server in ``session/new``'s ``mcpServers``, not yet connected."""
    for spec in servers if isinstance(servers, list) else []:
        if not isinstance(spec, dict):
            continue
        if isinstance(spec.get("url"), str) and spec.get("type", "http") == "http":
            curl = WINDOWS_CURL if in_wsl() and os.path.exists(WINDOWS_CURL) else None
            return McpClient(_Http(spec["url"], _pairs(spec.get("headers")), curl=curl))
        if isinstance(spec.get("command"), str):
            return McpClient(_Stdio(spec["command"], [str(a) for a in spec.get("args") or []], _pairs(spec.get("env"))))
    return None
