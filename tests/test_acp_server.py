"""ACP wire-shape tests for ``osiris_cli.acp``.

Message shapes follow the official ACP v1 schema and the sequence Intelligent Terminal's
probe sends (initialize -> session/new -> session/prompt with content blocks).
No network, no model: the server's built-in echo reply is what gets streamed.
"""

import io
import json
import uuid

from osiris_cli.acp import build_server
from osiris_cli.acp import __main__ as acp_main
from osiris_cli.acp import session as acp_session
from osiris_cli.acp.protocol import INVALID_PARAMS


def _server(sink):
    return build_server(tools=[], log=lambda _line: None, notify=sink.append)


def _new_session(server):
    resp = server.handle(
        {"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": "/tmp", "mcpServers": []}}
    )
    return resp["result"]["sessionId"]


def test_initialize_returns_acp_v1_shape():
    server = _server([])
    resp = server.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": 1, "clientCapabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}
    )
    result = resp["result"]
    assert type(result["protocolVersion"]) is int and result["protocolVersion"] == 1
    assert result["authMethods"] == []
    caps = result["agentCapabilities"]
    assert caps["loadSession"] is False
    assert caps["promptCapabilities"] == {"image": False, "audio": False, "embeddedContext": False}
    assert result["agentInfo"] == {"name": "osiris", "version": server.server_version}


def test_prompt_content_blocks_stream_an_agent_message_chunk_then_end_turn():
    sink = []
    server = _server(sink)
    sid = _new_session(server)
    resp = server.handle(
        {"jsonrpc": "2.0", "id": 3, "method": "session/prompt",
         "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "ping"}]}}
    )
    assert resp["result"]["stopReason"] == "end_turn"
    assert len(sink) == 1
    note = sink[0]
    assert "id" not in note and note["method"] == "session/update"
    assert note["params"]["sessionId"] == sid
    update = note["params"]["update"]
    assert update["sessionUpdate"] == "agent_message_chunk"
    assert update["content"]["type"] == "text"
    assert update["content"]["text"] == "[osiris-acp] no model wired; echo: ping"


def test_prompt_flattens_text_resource_link_and_embedded_text():
    sink = []
    server = _server(sink)
    sid = _new_session(server)
    blocks = [
        {"type": "text", "text": "summarize"},
        {"type": "resource_link", "name": "notes.md", "uri": "file:///tmp/notes.md"},
        {"type": "resource", "resource": {"uri": "file:///tmp/a.txt", "text": "alpha"}},
    ]
    server.handle({"jsonrpc": "2.0", "id": 3, "method": "session/prompt",
                   "params": {"sessionId": sid, "prompt": blocks}})
    text = sink[0]["params"]["update"]["content"]["text"]
    assert text.endswith("summarize\n[notes.md](file:///tmp/notes.md)\nalpha")


def test_prompt_refuses_unadvertised_content_types():
    sink = []
    server = _server(sink)
    sid = _new_session(server)
    resp = server.handle({"jsonrpc": "2.0", "id": 3, "method": "session/prompt",
                          "params": {"sessionId": sid, "prompt": [{"type": "image", "data": "", "mimeType": "image/png"}]}})
    assert resp["error"]["code"] == INVALID_PARAMS
    assert sink == []


def test_original_string_prompt_shape_still_accepted():
    sink = []
    server = _server(sink)
    sid = _new_session(server)
    resp = server.handle({"jsonrpc": "2.0", "id": 3, "method": "session/prompt",
                          "params": {"sessionId": sid, "prompt": "legacy"}})
    assert resp["result"]["stopReason"] == "end_turn"
    assert resp["result"]["text"].endswith("legacy")


def test_cancel_notification_gets_no_response():
    server = _server([])
    sid = _new_session(server)
    assert server.handle({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": sid}}) is None


def test_serve_forever_writes_only_jsonrpc_with_update_before_response(monkeypatch):
    fixed = uuid.UUID(int=1)
    monkeypatch.setattr(acp_session.uuid, "uuid4", lambda: fixed)
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}},
        {"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": "/tmp", "mcpServers": []}},
        {"jsonrpc": "2.0", "id": 3, "method": "session/prompt",
         "params": {"sessionId": str(fixed), "prompt": [{"type": "text", "text": "PONG?"}]}},
        {"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": str(fixed)}},
    ]
    reader = io.StringIO("".join(json.dumps(r) + "\n" for r in requests))
    writer = io.StringIO()
    server = build_server(tools=[], log=lambda _line: None)
    server.serve_forever(reader, writer)

    lines = [json.loads(line) for line in writer.getvalue().splitlines()]
    assert all(m.get("jsonrpc") == "2.0" for m in lines)
    shape = [m.get("id", m.get("method")) for m in lines]
    assert shape == [1, 2, "session/update", 3]
    assert server._notify is None  # stream notifier is detached after EOF


def test_check_reports_integer_protocol_version(capsys):
    assert acp_main.main(["--check"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["protocolVersion"] == 1 and type(report["protocolVersion"]) is int


def test_agent_bridge_reply_streams_for_content_block_prompts(tmp_path):
    # Same path as `osiris-acp --agent`, with an offline fake model instead of a provider.
    from osiris_cli.acp.agent_bridge import build_agent_prompt_handler
    from osiris_cli.runtime import GovernanceConfig
    from osiris_cli.runtime.testing import FakeChatClient

    def governance(cwd):
        return GovernanceConfig(
            workspace_root=cwd,
            ledger_path=str(tmp_path / "h" / "tasks" / "t.jsonl"),
            exchange_log=str(tmp_path / "h" / "living" / "e.jsonl"),
        )

    sink = []
    server = build_server(
        tools=[],
        log=lambda _line: None,
        notify=sink.append,
        prompt_handler=build_agent_prompt_handler(
            client=FakeChatClient(["governed answer"]), governance_factory=governance
        ),
    )
    sid = server.handle(
        {"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": str(tmp_path), "mcpServers": []}}
    )["result"]["sessionId"]
    resp = server.handle({"jsonrpc": "2.0", "id": 3, "method": "session/prompt",
                          "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "hi"}]}})
    assert resp["result"]["stopReason"] == "end_turn"
    assert [n["params"]["update"]["content"]["text"] for n in sink] == ["governed answer"]
