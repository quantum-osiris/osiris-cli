"""Security regression tests for osiris_cli.acp (S123: SEC-ACP-002, SEC-ACP-003, SEC-ACP-005)."""

from __future__ import annotations

import io
import json
import pytest

from osiris_cli.acp.agent_tools import build_readonly_file_tools
from osiris_cli.acp.protocol import MAX_FRAME_BYTES, JsonRpcProtocolError, read_message
from osiris_cli.acp.server import APPROVAL_ONCE, APPROVAL_SESSION, ACPServer, ACPTool
from osiris_cli.acp.tools import read_only_file_tools


def _call(server: ACPServer, method: str, params: dict | None = None) -> dict:
    msg = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        msg["params"] = params
    resp = server.handle(msg)
    assert resp is not None
    return resp


def test_sec_acp_002_sessionless_cwd_override_refused(tmp_path) -> None:
    (tmp_path / "hello.txt").write_text("ok", encoding="utf-8")
    server = ACPServer(read_only_file_tools())
    resp = _call(
        server,
        "tools/call",
        {"name": "read_file", "cwd": str(tmp_path), "arguments": {"path": "hello.txt"}},
    )
    assert "error" in resp
    assert "sessionId" in resp["error"]["message"]


def test_sec_acp_002_approval_receives_arguments_and_blocks_sessionless_allow_session() -> None:
    seen_requests: list[dict] = []

    def approve_once(name: str, req: dict) -> str:
        seen_requests.append(req)
        return APPROVAL_ONCE

    tool = ACPTool(
        name="guarded",
        description="guarded tool",
        input_schema={"type": "object"},
        handler=lambda args: f"ran:{args.get('x')}",
        approval_mode="ask",
    )
    server = ACPServer([tool], approval_responder=approve_once)
    resp = _call(server, "tools/call", {"name": "guarded", "arguments": {"x": "42"}})
    assert resp["result"]["content"][0]["text"] == "ran:42"
    assert seen_requests[0]["arguments"] == {"x": "42"}

    # Sessionless allow_session must fail closed (cannot share "?" key across callers)
    server2 = ACPServer([tool], approval_responder=lambda _n, _r: APPROVAL_SESSION)
    denied = _call(server2, "tools/call", {"name": "guarded", "arguments": {"x": "42"}})
    assert "error" in denied
    assert "sessionId" in denied["error"]["message"]


@pytest.mark.parametrize(
    "rel_path",
    [
        ".env",
        ".env.local",
        "ibm_apikey.json",
        ".osiris/keys/mobile_worker_ed25519.seed",
        ".osiris/keys/trusted_clients.json",
        ".osiris/enclave/operator.key",
        ".ssh/id_ed25519",
        ".config/gcloud/credentials.db",
        "papers/github-recovery-codes.txt",
        "release.keystore",
    ],
)
def test_sec_acp_003_blocks_secret_paths_in_both_acp_and_agent_tools(tmp_path, rel_path: str) -> None:
    target = tmp_path / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("DUMMY_SECRET_FIXTURE", encoding="utf-8")

    # 1. Direct ACP read_only_file_tools
    server = ACPServer(read_only_file_tools())
    sid = _call(server, "session/new", {"cwd": str(tmp_path)})["result"]["sessionId"]
    resp = _call(server, "tools/call", {"name": "read_file", "sessionId": sid, "arguments": {"path": rel_path}})
    assert resp["result"]["isError"] is True
    assert "SYS-025" in resp["result"]["content"][0]["text"]

    # 2. Agent bridge build_readonly_file_tools
    agent_read = {t.name: t for t in build_readonly_file_tools(str(tmp_path))}["read_file"]
    with pytest.raises(PermissionError, match="SYS-025"):
        agent_read.func(path=rel_path)


def test_sec_acp_005_rejects_oversized_content_length_and_line() -> None:
    huge_header = f"Content-Length: {MAX_FRAME_BYTES + 1}\r\n\r\n{{}}"
    with pytest.raises(JsonRpcProtocolError, match="MAX_FRAME_BYTES"):
        read_message(io.StringIO(huge_header))

    huge_line = "{" + ("a" * (MAX_FRAME_BYTES + 16))
    with pytest.raises(JsonRpcProtocolError, match="MAX_FRAME_BYTES"):
        read_message(io.StringIO(huge_line))
