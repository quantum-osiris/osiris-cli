"""JSON-RPC 2.0 framing over a pair of text streams for the ACP server.

Two framings are accepted on input so the server works with both editor styles:

* newline-delimited JSON (one JSON-RPC object per line) -- the default;
* an ``LSP``-style ``Content-Length: N`` header block followed by an ``N``-byte body
  (standard, not invented specifically for this project).

Output is always newline-delimited JSON-RPC, flushed per message. The transport never
writes diagnostics to stdout: log lines belong on stderr so stdout stays pure protocol.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional, TextIO

JSONRPC_VERSION = "2.0"
MAX_FRAME_BYTES = 4 * 1024 * 1024  # 4 MiB hard cap against OOM framing DoS (SEC-ACP-005)

# Standard JSON-RPC 2.0 error codes (https://www.jsonrpc.org/specification#error_object).
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


class JsonRpcProtocolError(Exception):
    """Raised when an inbound frame cannot be parsed as a JSON-RPC object."""


class JsonRpcError(Exception):
    """An error to surface to the peer as a JSON-RPC ``error`` object."""

    def __init__(self, code: int, message: str, data: Optional[Any] = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


def _read_framed_body(stream: TextIO, first_line: str) -> str:
    """Read an LSP-style ``Content-Length`` body given the first header line."""
    headers: Dict[str, str] = {}
    line = first_line.strip()
    while line:
        if ":" not in line:
            raise JsonRpcProtocolError(f"malformed header line: {line!r}")
        key, value = line.split(":", 1)
        headers[key.strip().lower()] = value.strip()
        line = (stream.readline() or "").rstrip("\r\n")
    raw_length = headers.get("content-length")
    if raw_length is None:
        raise JsonRpcProtocolError("Content-Length header block without Content-Length")
    try:
        length = int(raw_length)
    except ValueError as exc:
        raise JsonRpcProtocolError(f"invalid Content-Length: {raw_length!r}") from exc
    if length < 0:
        raise JsonRpcProtocolError(f"negative Content-Length: {length}")
    if length > MAX_FRAME_BYTES:
        raise JsonRpcProtocolError(f"Content-Length {length} exceeds MAX_FRAME_BYTES ({MAX_FRAME_BYTES})")
    # LSP Content-Length declares UTF-8 byte length, not Python code-point count (SEAM-ACP-05).
    chunks: list[str] = []
    byte_count = 0
    while byte_count < length:
        ch = stream.read(1)
        if not ch:
            raise JsonRpcProtocolError("truncated body for declared Content-Length")
        chunks.append(ch)
        byte_count += len(ch.encode("utf-8"))
    if byte_count != length:
        raise JsonRpcProtocolError("UTF-8 character boundary mismatch for declared Content-Length")
    return "".join(chunks)


def read_message(stream: TextIO) -> Optional[Dict[str, Any]]:
    """Read one JSON-RPC message; return ``None`` at end of stream.

    Blank lines are skipped. Raises :class:`JsonRpcProtocolError` for a frame that is
    not a JSON object with at least a ``method`` (request/notification) or an ``id``
    and ``result``/``error`` (response).
    """
    while True:
        line = stream.readline(MAX_FRAME_BYTES + 2)
        if not line:
            return None
        if len(line) > MAX_FRAME_BYTES and not line.endswith("\n"):
            raise JsonRpcProtocolError(f"JSON-RPC line exceeds MAX_FRAME_BYTES ({MAX_FRAME_BYTES})")
        stripped = line.lstrip("\ufeff").strip()
        if not stripped:
            continue
        if stripped.lower().startswith("content-length:"):
            body = _read_framed_body(stream, stripped)
        else:
            body = stripped
        try:
            message = json.loads(body)
        except json.JSONDecodeError as exc:
            raise JsonRpcProtocolError(f"invalid JSON frame: {exc}") from exc
        if not isinstance(message, dict):
            raise JsonRpcProtocolError("JSON-RPC frame must be an object")
        if message.get("jsonrpc") not in (None, JSONRPC_VERSION):
            raise JsonRpcProtocolError("unsupported jsonrpc version")
        return message


def write_message(stream: TextIO, message: Dict[str, Any]) -> None:
    """Serialize one JSON-RPC message as a single line and flush it."""
    payload = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
    stream.write(payload)
    stream.write("\n")
    stream.flush()


def make_result(request_id: Any, result: Any) -> Dict[str, Any]:
    return {"jsonrpc": JSONRPC_VERSION, "id": request_id, "result": result}


def make_error(request_id: Any, code: int, message: str, data: Optional[Any] = None) -> Dict[str, Any]:
    error: Dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": JSONRPC_VERSION, "id": request_id, "error": error}


def make_notification(method: str, params: Dict[str, Any]) -> Dict[str, Any]:
    """A JSON-RPC notification: no ``id``, so the peer never answers it."""
    return {"jsonrpc": JSONRPC_VERSION, "method": method, "params": params}
