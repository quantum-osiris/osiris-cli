"""Offline tests for the OSIRIS ACP stdio server.

Everything runs against in-memory streams: no network, no model, no $OSIRIS_HOME writes.
"""

from __future__ import annotations

import json
import time

from osiris_cli.acp.server import (
    APPROVAL_DENY,
    APPROVAL_ONCE,
    ACPServer,
    ACPTool,
)
from osiris_cli.acp.tools import read_only_file_tools


def call(server: ACPServer, method: str, params=None, req_id=1):
    message = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        message["params"] = params
    return server.handle(message)


def _const_tool(name="echo", toolset="file", approval_mode="never", value="ok"):
    def handler(arguments, **_kw):
        return {"value": value, "args": arguments}

    return ACPTool(
        name=name,
        description="test tool",
        input_schema={"type": "object", "properties": {}},
        handler=handler,
        toolset=toolset,
        approval_mode=approval_mode,
    )


def test_initialize_reports_capabilities():
    server = ACPServer([_const_tool()])
    resp = call(server, "initialize")
    assert resp["jsonrpc"] == "2.0"
    result = resp["result"]
    assert result["serverInfo"]["name"] == "osiris"
    assert "tools" in result["capabilities"]
    assert result["capabilities"]["session"]["prompt"] is True


def test_ping():
    server = ACPServer([_const_tool()])
    assert call(server, "ping")["result"] == {"status": "pong"}


def test_unknown_method_is_method_not_found():
    server = ACPServer([_const_tool()])
    resp = call(server, "does/not/exist")
    assert resp["error"]["code"] == -32601


def test_tools_list_excludes_disabled_toolset():
    tools = [_const_tool("a", toolset="file"), _const_tool("b", toolset="messaging")]
    server = ACPServer(tools)
    names = {t["name"] for t in call(server, "tools/list")["result"]["tools"]}
    assert names == {"a"}


def test_tools_list_respects_platform_override():
    tools = [_const_tool("a", toolset="file"), _const_tool("b", toolset="web")]
    server = ACPServer(tools, platform_toolsets=["web"])
    names = {t["name"] for t in call(server, "tools/list")["result"]["tools"]}
    assert names == {"b"}


def test_tools_call_returns_text_content():
    server = ACPServer([_const_tool(value="hello")])
    resp = call(server, "tools/call", {"name": "echo", "arguments": {"x": 1}})
    content = resp["result"]["content"][0]
    assert content["type"] == "text"
    assert json.loads(content["text"]) == {"value": "hello", "args": {"x": 1}}


def test_tools_call_unknown_tool_is_error():
    server = ACPServer([_const_tool()])
    resp = call(server, "tools/call", {"name": "missing", "arguments": {}})
    assert resp["error"]["code"] == -32601


def test_tool_handler_failure_is_reported_as_iserror():
    def boom(arguments, **_kw):
        raise RuntimeError("nope")

    server = ACPServer(
        [ACPTool("boom", "fails", {"type": "object", "properties": {}}, boom)]
    )
    resp = call(server, "tools/call", {"name": "boom", "arguments": {}})
    assert resp["result"]["isError"] is True
    assert "RuntimeError" in resp["result"]["content"][0]["text"]


def test_session_new_binds_cwd_and_prompt_uses_it(tmp_path):
    server = ACPServer(
        [_const_tool()],
        prompt_handler=lambda session, text: f"{session.cwd}|{text}",
    )
    new = call(server, "session/new", {"cwd": str(tmp_path)})["result"]
    assert new["cwd"] == str(tmp_path)
    sid = new["sessionId"]
    reply = call(server, "session/prompt", {"sessionId": sid, "prompt": "hi"})["result"]
    assert reply["text"] == f"{tmp_path}|hi"
    assert reply["stopReason"] == "end_turn"


def test_session_prompt_unknown_session_is_error():
    server = ACPServer([_const_tool()])
    resp = call(server, "session/prompt", {"sessionId": "nope", "prompt": "hi"})
    assert resp["error"]["code"] == -32602


def test_read_file_tool_confined_to_session_cwd(tmp_path):
    (tmp_path / "hello.txt").write_text("wave function", encoding="utf-8")
    server = ACPServer(read_only_file_tools())
    sid = call(server, "session/new", {"cwd": str(tmp_path)})["result"]["sessionId"]
    resp = call(
        server, "tools/call", {"name": "read_file", "sessionId": sid, "arguments": {"path": "hello.txt"}}
    )
    assert resp["result"]["content"][0]["text"] == "wave function"


def test_read_file_rejects_path_escape(tmp_path):
    (tmp_path.parent / "secret.txt").write_text("hidden", encoding="utf-8")
    server = ACPServer(read_only_file_tools())
    sid = call(server, "session/new", {"cwd": str(tmp_path)})["result"]["sessionId"]
    resp = call(
        server,
        "tools/call",
        {"name": "read_file", "sessionId": sid, "arguments": {"path": "../secret.txt"}},
    )
    assert resp["result"]["isError"] is True
    assert "escapes" in resp["result"]["content"][0]["text"]


def test_approval_deny_blocks_tool():
    approved = _const_tool("risky", approval_mode="ask")
    server = ACPServer([approved], approval_responder=lambda name, req: APPROVAL_DENY)
    resp = call(server, "tools/call", {"name": "risky", "arguments": {}})
    assert "error" in resp
    assert "denied" in resp["error"]["message"]


def test_approval_once_allows_tool():
    server = ACPServer(
        [_const_tool("risky", approval_mode="ask")],
        approval_responder=lambda name, req: APPROVAL_ONCE,
    )
    resp = call(server, "tools/call", {"name": "risky", "arguments": {}})
    assert resp["result"]["content"][0]["type"] == "text"


def test_approval_timeout_denies():
    def slow(name, req):
        time.sleep(0.05)
        return APPROVAL_ONCE

    server = ACPServer(
        [_const_tool("risky", approval_mode="ask")],
        approval_responder=slow,
        approvals_timeout_s=0.01,
    )
    resp = call(server, "tools/call", {"name": "risky", "arguments": {}})
    assert "error" in resp


def test_serve_forever_keeps_stdout_pure(tmp_path, monkeypatch):
    import io

    logs = []
    server = ACPServer(read_only_file_tools(), log=logs.append)
    reader = io.StringIO(
        "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
                json.dumps({"jsonrpc": "2.0", "id": 3, "method": "ping"}),
                "",
            ]
        )
    )
    writer = io.StringIO()
    server.serve_forever(reader, writer)

    lines = [ln for ln in writer.getvalue().splitlines() if ln.strip()]
    assert len(lines) == 3
    for ln in lines:
        parsed = json.loads(ln)
        assert parsed["jsonrpc"] == "2.0"
        assert "id" in parsed
    # The log sink received the shutdown notice; none of it leaked to stdout.
    assert any("input closed" in line for line in logs)


def test_check_mode_prints_json(capsys):
    from osiris_cli.acp.__main__ import main

    rc = main(["--check"])
    out = capsys.readouterr().out.strip()
    assert rc == 0
    report = json.loads(out)
    assert report["transport"] == "stdio"
    assert "read_file" in report["tools"]


def test_version_mode(capsys):
    from osiris_cli.acp.__main__ import main

    rc = main(["--version"])
    assert rc == 0
    assert "osiris-acp" in capsys.readouterr().out
