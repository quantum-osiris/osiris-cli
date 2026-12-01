"""A loopback model server for tests: OpenAI-compatible (/v1/models, /v1/chat/completions, with SSE
streaming) and Ollama-compatible (/api/tags, /api/chat, with NDJSON streaming) on 127.0.0.1.

Replies are scripted: each chat request pops the next entry of ``replies`` (a message dict such as
``{"content": "...", "tool_calls": [...]}``, or a callable taking the request body). Every request
is recorded with its headers, so tests can check exactly what a provider adapter sent.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional, Sequence, Union

Reply = Union[Dict[str, Any], Callable[[Dict[str, Any]], Dict[str, Any]]]


class FakeLLMServer:
    def __init__(self, openai_models: Sequence[str] = ("fake-model",), ollama_models: Sequence[Dict[str, Any]] = (),
                 replies: Optional[List[Reply]] = None) -> None:
        self.openai_models = list(openai_models)
        self.ollama_models = list(ollama_models)
        self.replies: List[Reply] = list(replies or [])
        self.requests: List[Dict[str, Any]] = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def _send_json(self, status: int, obj: Any) -> None:
                data = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _record(self, body: Any) -> None:
                server.requests.append({"method": self.command, "path": self.path,
                                        "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})

            def do_GET(self) -> None:
                self._record(None)
                if self.path.endswith("/models"):
                    self._send_json(200, {"data": [{"id": m, "object": "model"} for m in server.openai_models]})
                elif self.path == "/api/tags":
                    self._send_json(200, {"models": server.ollama_models})
                else:
                    self._send_json(404, {"error": "not found"})

            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                self._record(body)
                if not server.replies:
                    self._send_json(500, {"error": "no scripted reply left"})
                    return
                reply = server.replies.pop(0)
                message = reply(body) if callable(reply) else dict(reply)
                if self.path.endswith("/chat/completions"):
                    if body.get("stream"):
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.end_headers()
                        for piece in _pieces(message.get("content", "")):
                            chunk = {"choices": [{"delta": {"content": piece}}]}
                            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                        self.wfile.write(b"data: [DONE]\n\n")
                        return
                    finish = "tool_calls" if message.get("tool_calls") else "stop"
                    self._send_json(200, {"model": body.get("model"), "usage": {"prompt_tokens": 7, "completion_tokens": 3},
                                          "choices": [{"message": {"role": "assistant", **message}, "finish_reason": finish}]})
                elif self.path == "/api/chat":
                    if body.get("stream"):
                        self.send_response(200)
                        self.send_header("Content-Type", "application/x-ndjson")
                        self.end_headers()
                        for piece in _pieces(message.get("content", "")):
                            self.wfile.write((json.dumps({"message": {"content": piece}, "done": False}) + "\n").encode())
                        self.wfile.write((json.dumps({"message": {"content": ""}, "done": True}) + "\n").encode())
                        return
                    self._send_json(200, {"model": body.get("model"), "done": True,
                                          "message": {"role": "assistant", **message}})
                else:
                    self._send_json(404, {"error": "not found"})

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> "FakeLLMServer":
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()

    def chat_bodies(self) -> List[Dict[str, Any]]:
        return [r["body"] for r in self.requests if r["method"] == "POST"]


def _pieces(text: str) -> List[str]:
    words = text.split(" ")
    return [w + (" " if i < len(words) - 1 else "") for i, w in enumerate(words)] if text else []
