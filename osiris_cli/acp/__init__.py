"""OSIRIS ACP integration: an editor-facing JSON-RPC 2.0 server over stdio.

The wire transport and the tool methods (``initialize``, ``ping``, ``tools/list``,
``tools/call``) mirror the in-repo ``osiris.mcp`` server, which is the grounding for
these names. The ``session/*`` methods follow the editor Agent Client Protocol shape
(``session/new``, ``session/prompt``, ``session/cancel``) so an ACP host can drive an
OSIRIS session; they are isolated in :mod:`osiris_cli.acp.server` and are meant to be
re-validated against the official ``agent-client-protocol`` schema once that optional
package is installed. Nothing here reaches the network; stdout carries only JSON-RPC.
"""

from .protocol import (
    JsonRpcError,
    JsonRpcProtocolError,
    read_message,
    write_message,
)
from .session import Session, SessionManager
from .toolset import (
    DEFAULT_ACP_TOOLSETS,
    EXCLUDED_ACP_TOOLSETS,
    select_toolsets,
)
from .server import ACPServer, ACPTool, ToolInvocationError, build_server

__all__ = [
    "JsonRpcError",
    "JsonRpcProtocolError",
    "read_message",
    "write_message",
    "Session",
    "SessionManager",
    "DEFAULT_ACP_TOOLSETS",
    "EXCLUDED_ACP_TOOLSETS",
    "select_toolsets",
    "ACPServer",
    "ACPTool",
    "ToolInvocationError",
    "build_server",
]
