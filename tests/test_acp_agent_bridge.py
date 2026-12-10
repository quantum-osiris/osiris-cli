"""Offline tests for the ACP -> governed runtime Agent bridge."""

from __future__ import annotations

from pathlib import Path

from osiris_cli.acp.agent_bridge import build_agent_prompt_handler
from osiris_cli.acp.server import ACPServer
from osiris_cli.acp.session import Session
from osiris_cli.runtime import GovernanceConfig
from osiris_cli.runtime.testing import FakeChatClient, call_response


def _governance(tmp_path: Path) -> GovernanceConfig:
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    return GovernanceConfig(
        workspace_root=str(workspace),
        ledger_path=str(tmp_path / "home" / "tasks" / "task_runs.jsonl"),
        exchange_log=str(tmp_path / "home" / "living" / "exchanges.jsonl"),
    )


def _session(tmp_path: Path) -> Session:
    return Session(session_id="s-1", cwd=str(tmp_path))


def test_handler_returns_agent_text(tmp_path):
    handler = build_agent_prompt_handler(
        client=FakeChatClient(["hello from the agent"]),
        governance_factory=lambda cwd: _governance(tmp_path),
    )
    assert handler(_session(tmp_path), "hi") == "hello from the agent"


def test_handler_binds_session_cwd_as_workspace(tmp_path):
    seen = {}

    def factory(cwd):
        seen["cwd"] = cwd
        return _governance(tmp_path)

    handler = build_agent_prompt_handler(
        client=FakeChatClient(["ok"]),
        governance_factory=factory,
    )
    handler(_session(tmp_path), "hi")
    assert seen["cwd"] == str(tmp_path)


def test_session_prompt_end_to_end_uses_agent(tmp_path):
    server = ACPServer(
        [],
        prompt_handler=build_agent_prompt_handler(
            client=FakeChatClient(["answer via runtime"]),
            governance_factory=lambda cwd: _governance(tmp_path),
        ),
    )
    new = server.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)}}
    )["result"]
    resp = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session/prompt",
            "params": {"sessionId": new["sessionId"], "prompt": "hello"},
        }
    )
    assert resp["result"]["text"] == "answer via runtime"
    assert resp["result"]["stopReason"] == "end_turn"


def test_prompt_failure_is_fail_closed(tmp_path):
    def bad_factory(cwd):
        raise RuntimeError("no governance configured")

    server = ACPServer(
        [],
        prompt_handler=build_agent_prompt_handler(
            client=FakeChatClient(["unused"]),
            governance_factory=bad_factory,
        ),
    )
    new = server.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)}}
    )["result"]
    resp = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session/prompt",
            "params": {"sessionId": new["sessionId"], "prompt": "hello"},
        }
    )
    assert "error" in resp
    assert "governance" in resp["error"]["message"]


def _governance_at(cwd, tmp_path):
    return GovernanceConfig(
        workspace_root=cwd,
        ledger_path=str(tmp_path / 'h' / 'tasks' / 't.jsonl'),
        exchange_log=str(tmp_path / 'h' / 'living' / 'e.jsonl'),
    )


def test_agent_reads_a_workspace_file_via_tool(tmp_path):
    (tmp_path / 'hello.txt').write_text('gamma rays', encoding='utf-8')
    client = FakeChatClient([call_response('read_file', {'path': 'hello.txt'}), 'the answer'])
    handler = build_agent_prompt_handler(
        client=client,
        governance_factory=lambda cwd: _governance_at(cwd, tmp_path),
    )
    assert handler(_session(tmp_path), 'read hello') == 'the answer'


def test_multi_turn_is_preserved_across_prompts(tmp_path):
    server = ACPServer(
        [],
        prompt_handler=build_agent_prompt_handler(
            client=FakeChatClient(['first answer', 'second answer']),
            governance_factory=lambda cwd: _governance(tmp_path),
        ),
    )
    sid = server.handle(
        {'jsonrpc': '2.0', 'id': 1, 'method': 'session/new', 'params': {'cwd': str(tmp_path)}}
    )['result']['sessionId']
    first = server.handle(
        {'jsonrpc': '2.0', 'id': 2, 'method': 'session/prompt', 'params': {'sessionId': sid, 'prompt': 'a'}}
    )['result']['text']
    second = server.handle(
        {'jsonrpc': '2.0', 'id': 3, 'method': 'session/prompt', 'params': {'sessionId': sid, 'prompt': 'b'}}
    )['result']['text']
    assert (first, second) == ('first answer', 'second answer')
