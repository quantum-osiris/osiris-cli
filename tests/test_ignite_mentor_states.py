"""Independent, order-free tests of how /ignite reports the mentor (IGNITION_TEST_ISOLATION).

Each case drives the real `OllamaMentor` discovery against a loopback HTTP server started by
the test (or a closed port), so nothing depends on whether Ollama runs on this machine or on
state left behind by earlier tests. `get_living` is the only seam that is patched.
"""
from __future__ import annotations

import io
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from osiris_cli.living import OllamaMentor
from osiris_cli.osiris_repl import OsirisReplState, execute_ignite

GATE = {"open": False, "n": 0, "core_bpb": None, "unigram_bpb": None, "stale": 0}
READY = "DELIBERATIVE MESH READY"
STANDBY = "STANDBY (mentor offline)"


def _serve(body: bytes, status: int = 200):
    class H(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def _closed_port_base() -> str:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()                                         # nothing listens here now
    return f"http://127.0.0.1:{port}"


def _ignite(mentor, gate=lambda: dict(GATE)):
    living = SimpleNamespace(mentor=mentor, gate=gate)
    buf = io.StringIO()
    with patch("osiris_cli.osiris_repl.get_living", return_value=living), patch("sys.stdout", buf):
        res = execute_ignite(OsirisReplState(), dry_run=True)
    return buf.getvalue(), res


@pytest.fixture()
def server():
    started = []

    def start(body: bytes, status: int = 200):
        srv, base = _serve(body, status)
        started.append(srv)
        return base

    yield start
    for srv in started:
        srv.shutdown()
        srv.server_close()


def test_mentor_available(server):
    base = server(json.dumps({"models": [{"name": "qwen2.5-coder:7b"}]}).encode())
    out, res = _ignite(OllamaMentor(base=base))
    assert "Mentor Substrate: qwen2.5-coder:7b" in out
    assert READY in out and STANDBY not in out
    assert res["status"] == "DRY_RUN"


def test_mentor_offline_connection_refused():
    out, _ = _ignite(OllamaMentor(base=_closed_port_base()))
    assert STANDBY in out and READY not in out


def test_mentor_timeout():
    mentor = OllamaMentor(base="http://127.0.0.1:9")
    with patch("osiris_cli.living.urllib.request.urlopen", side_effect=TimeoutError("timed out")):
        out, _ = _ignite(mentor)
    assert STANDBY in out and READY not in out


@pytest.mark.parametrize("body", [
    b"not json",
    b"[]",                                            # JSON, but not an object
    b'{"models": "qwen"}',                            # wrong container type
    b'{"models": [{"nam": "x"}]}',                    # missing name
    b'{"models": [{"name": 5}]}',                     # non-string name
    b'{"models": [{"name": ""}]}',                    # empty name
])
def test_malformed_provider_response_is_not_readiness(server, body):
    out, _ = _ignite(OllamaMentor(base=server(body)))
    assert STANDBY in out and READY not in out


def test_model_unavailable_empty_listing(server):
    out, _ = _ignite(OllamaMentor(base=server(b'{"models": []}')))
    assert "Mentor Substrate: none reachable" in out
    assert STANDBY in out and READY not in out


def test_runtime_initialization_failure():
    buf = io.StringIO()
    with patch("osiris_cli.osiris_repl.get_living", side_effect=RuntimeError("core failed to load")), \
            patch("sys.stdout", buf):
        res = execute_ignite(OsirisReplState(), dry_run=True)
    out = buf.getvalue()
    assert STANDBY in out and READY not in out
    assert "offline (runtime unavailable)" in out
    assert res["status"] == "DRY_RUN"


def test_gate_failure_does_not_masquerade_as_mentor_outage(server):
    base = server(json.dumps({"models": [{"name": "qwen2.5-coder:7b"}]}).encode())

    def broken_gate():
        raise ValueError("held-out split unreadable")

    out, _ = _ignite(OllamaMentor(base=base), gate=broken_gate)
    assert "Mentor Substrate: qwen2.5-coder:7b" in out
    assert "offline (held-out split unreadable) [SYS-026]" in out
    assert READY in out                               # the mentor is reachable; the gate is reported separately
