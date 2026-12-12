"""Offline verification suite for GATE-ACP-02 (SEAM-ACP-01..05)."""

from __future__ import annotations

import io
import json
from pathlib import Path

from osiris_cli.acp.agent_bridge import build_agent_prompt_handler
from osiris_cli.acp.protocol import read_message
from osiris_cli.acp.server import ACPServer, ACPTool
from osiris_cli.acp.tools import read_only_file_tools
from osiris_cli.runtime import tool
from osiris_cli.runtime.testing import FakeChatClient


def test_seam_acp_01_blocks_age_history_archive_and_filters_list_files(tmp_path: Path) -> None:
    repo = tmp_path / "work"
    repo.mkdir()
    (repo / "README.md").write_text("safe text\n", encoding="utf-8")
    (repo / ".env.local").write_text("SECRET=1\n", encoding="utf-8")
    (repo / "vault.age").write_text("AGE-SECRET\n", encoding="utf-8")
    (repo / ".bash_history").write_text("export TOKEN=1\n", encoding="utf-8")
    (repo / "id_ed25519_beta").write_text("PRIVATE\n", encoding="utf-8")
    attic = repo / "attic"
    attic.mkdir()
    (attic / "old.py").write_text("x = 1\n", encoding="utf-8")

    srv = ACPServer(read_only_file_tools())
    sid = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(repo)}})["result"]["sessionId"]

    listed = srv.handle(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"sessionId": sid, "name": "list_files", "arguments": {"path": "."}}}
    )["result"]
    names = json.loads(listed["content"][0]["text"])
    assert names == ["README.md"]

    for blocked in (".env.local", "vault.age", ".bash_history", "id_ed25519_beta", "attic/old.py"):
        res = srv.handle(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"sessionId": sid, "name": "read_file", "arguments": {"path": blocked}}}
        )["result"]
        assert res.get("isError") is True


def test_seam_acp_02_session_new_rejects_home_root_and_archive_cwd(tmp_path: Path) -> None:
    srv = ACPServer(read_only_file_tools())
    home_resp = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(Path.home())}})
    assert "error" in home_resp

    root_resp = srv.handle({"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": "/"}})
    assert "error" in root_resp

    arch = tmp_path / "archive" / "sub"
    arch.mkdir(parents=True)
    arch_resp = srv.handle({"jsonrpc": "2.0", "id": 3, "method": "session/new", "params": {"cwd": str(arch)}})
    assert "error" in arch_resp


def test_seam_acp_03_agent_bridge_withholds_sys024_rejected_claim(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    fake = FakeChatClient(["We verified theta_lock = 51.843 degrees and Phi = 0.7734 on live hardware."])
    handler = build_agent_prompt_handler(client=fake)
    srv = ACPServer(read_only_file_tools(), prompt_handler=handler)
    sid = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(ws)}})["result"]["sessionId"]
    out = srv.handle(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session/prompt",
            "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "Summarize theta_lock."}]},
        }
    )["result"]["text"]
    assert "SYS-024" in out or "51.843" not in out


def test_seam_acp_04_from_function_tool_enforces_workspace_and_secret_confinement(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / ".env").write_text("NOPE=1\n", encoding="utf-8")
    (ws / "ok.txt").write_text("hello\n", encoding="utf-8")

    @tool(effects=("read",), path_params=("path",))
    def custom_reader(path: str) -> str:
        """Read file via FunctionTool."""
        return (ws / path).read_text(encoding="utf-8")

    srv = ACPServer([ACPTool.from_function_tool(custom_reader)])
    sid = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(ws)}})["result"]["sessionId"]

    blocked = srv.handle(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"sessionId": sid, "name": "custom_reader", "arguments": {"path": ".env"}}}
    )["result"]
    assert blocked.get("isError") is True

    escaped = srv.handle(
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"sessionId": sid, "name": "custom_reader", "arguments": {"path": "../outside.txt"}}}
    )["result"]
    assert escaped.get("isError") is True


def test_seam_acp_05_utf8_bom_multibyte_content_length_and_session_list(tmp_path: Path) -> None:
    payload_obj = {"jsonrpc": "2.0", "id": 7, "method": "ping", "params": {"note": "Λ_3→7 Φ"}}
    raw_bytes = json.dumps(payload_obj, ensure_ascii=False).encode("utf-8")
    assert len(raw_bytes) > len(raw_bytes.decode("utf-8"))

    framed = f"\ufeffContent-Length: {len(raw_bytes)}\r\n\r\n".encode("utf-8") + raw_bytes
    stream = io.TextIOWrapper(io.BytesIO(framed), encoding="utf-8")
    parsed = read_message(stream)
    assert parsed is not None
    assert parsed["id"] == 7
    assert parsed["params"]["note"] == "Λ_3→7 Φ"

    ws = tmp_path / "ws"
    ws.mkdir()
    srv = ACPServer(read_only_file_tools())
    sid = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(ws)}})["result"]["sessionId"]
    listed = srv.handle({"jsonrpc": "2.0", "id": 2, "method": "session/list", "params": {}})["result"]["sessions"]
    assert len(listed) == 1 and listed[0]["sessionId"] == sid
