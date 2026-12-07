"""OSIRIS runtime: governed agents, tools, middleware, sessions, telemetry, workflows and
multi-agent orchestrations.

Re-engineered from Microsoft Agent Framework (MIT; see THIRD_PARTY_NOTICES.md and PORT_MAP.md) with
OSIRIS's governance built in: every agent runs inside the governance stack in ``_governance``, its
runs are recorded in the canonical task ledger, and its tool calls are checked by the existing
exec policy, governance scope and SYS-025 AST firewall.

Quick start::

    from osiris_cli.runtime import Agent, GovernanceConfig, ProviderChatClient, tool
    from osiris_cli.providers.ollama_compat import OllamaCompatibilityProvider

    @tool(effects=("read",), path_params=("path",))
    def count_lines(path: str) -> int:
        '''Count the lines in a workspace file.'''
        with open(path, encoding="utf-8") as f:
            return sum(1 for _ in f)

    agent = Agent(ProviderChatClient(OllamaCompatibilityProvider(model="qwen2.5-coder:7b")),
                  tools=[count_lines], governance=GovernanceConfig(workspace_root="."))
    print(agent.run_sync("How many lines are in README.md?").text)
"""

from ._agents import Agent
from ._checkpoints import (
                          CheckpointEncodingError,
                          CheckpointError,
                          CheckpointIntegrityError,
                          CheckpointStorage,
                          FileCheckpointStorage,
                          InMemoryCheckpointStorage,
                          WorkflowCheckpoint,
                          register_checkpoint_type,
)
from ._clients import AnthropicChatClient, ChatClient, ChatClientError, ProviderChatClient
from ._governance import (
                          ApprovalRequest,
                          GovernanceConfig,
                          GovernancePolicyError,
                          GovernanceRequiredError,
                          GovernanceStack,
                          PolicyRefusal,
                          load_runtime_policy,
                          make_exec_tool,
)
from ._middleware import (
                          AgentContext,
                          AgentMiddleware,
                          ChatContext,
                          ChatMiddleware,
                          FunctionInvocationContext,
                          FunctionMiddleware,
                          MiddlewareFailure,
                          MiddlewareTermination,
                          RunState,
                          agent_middleware,
                          chat_middleware,
                          function_middleware,
)
from ._orchestrations import (
                          AgentExecutor,
                          AgentResult,
                          ConcurrentBuilder,
                          GroupChatBuilder,
                          GroupChatState,
                          HandoffBuilder,
                          HandoffUserInputRequest,
                          MagenticBuilder,
                          MagenticResult,
                          SequentialBuilder,
                          default_aggregate,
                          parse_progress_ledger,
                          round_robin,
)
from ._sessions import (
                          AgentSession,
                          ContextAdditions,
                          ContextProvider,
                          FileHistoryProvider,
                          HistoryIntegrityError,
                          HistoryProvider,
                          InMemoryHistoryProvider,
)
from ._telemetry import SpanRecorder
from ._tools import FunctionTool, InvocationConfig, ToolArgumentError, ToolError, tool
from ._types import (
                          AgentResponse,
                          AgentResponseUpdate,
                          ChatResponse,
                          ChatResponseUpdate,
                          Content,
                          Message,
                          UsageDetails,
)
from ._workflows import (
                          BLOCKED,
                          CANCELLED,
                          COMPLETED,
                          FAILED,
                          IDLE_WITH_PENDING_REQUESTS,
                          STOPPED,
                          Case,
                          Default,
                          Executor,
                          FunctionExecutor,
                          RequestInfo,
                          Workflow,
                          WorkflowBuilder,
                          WorkflowContext,
                          WorkflowError,
                          WorkflowEvent,
                          WorkflowGovernanceError,
                          WorkflowRunResult,
                          executor,
                          handler,
                          response_handler,
                          run_blocking,
)

SOURCE_FRAMEWORK = "microsoft/agent-framework"
SOURCE_COMMIT = "567e4d458b59b83ac9b19088a43a2853094c6df1"

__all__ = [
    "Agent", "AgentContext", "AgentMiddleware", "AgentResponse", "AgentResponseUpdate", "AgentSession",
    "AnthropicChatClient", "ApprovalRequest", "ChatClient", "ChatClientError", "ChatContext", "ChatMiddleware",
    "ChatResponse", "ChatResponseUpdate", "Content", "ContextAdditions", "ContextProvider", "FileHistoryProvider",
    "FunctionInvocationContext", "FunctionMiddleware", "FunctionTool", "GovernanceConfig", "GovernancePolicyError",
    "GovernanceRequiredError", "GovernanceStack", "HistoryIntegrityError", "HistoryProvider",
    "InMemoryHistoryProvider", "InvocationConfig", "Message", "MiddlewareFailure", "MiddlewareTermination",
    "PolicyRefusal", "ProviderChatClient", "RunState", "SOURCE_COMMIT", "SOURCE_FRAMEWORK", "SpanRecorder",
    "ToolArgumentError", "ToolError", "UsageDetails", "agent_middleware", "chat_middleware", "function_middleware",
    "load_runtime_policy", "make_exec_tool", "tool",
    # Phase 2: workflows, checkpoints, orchestrations
    "AgentExecutor", "AgentResult", "BLOCKED", "CANCELLED", "COMPLETED", "Case", "CheckpointEncodingError",
    "CheckpointError", "CheckpointIntegrityError", "CheckpointStorage", "ConcurrentBuilder", "Default", "Executor",
    "FAILED", "FileCheckpointStorage", "FunctionExecutor", "GroupChatBuilder", "GroupChatState", "HandoffBuilder",
    "HandoffUserInputRequest", "IDLE_WITH_PENDING_REQUESTS", "InMemoryCheckpointStorage", "MagenticBuilder",
    "MagenticResult", "RequestInfo", "STOPPED", "SequentialBuilder", "Workflow", "WorkflowBuilder",
    "WorkflowCheckpoint", "WorkflowContext", "WorkflowError", "WorkflowEvent", "WorkflowGovernanceError",
    "WorkflowRunResult", "default_aggregate", "executor", "handler", "parse_progress_ledger",
    "register_checkpoint_type", "response_handler", "round_robin", "run_blocking",
]
