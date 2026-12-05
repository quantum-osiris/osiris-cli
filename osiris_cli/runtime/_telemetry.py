# Portions adapted from microsoft/agent-framework@567e4d458b59b83ac9b19088a43a2853094c6df1
# python/packages/core/agent_framework/observability.py (OtelAttr: the OpenTelemetry GenAI
# semantic-convention attribute names, and one span per agent run, model call and tool call).
# MIT License, Copyright (c) Microsoft Corporation. See THIRD_PARTY_NOTICES.md and PORT_MAP.md.
"""Spans for agent runs, model calls and tool calls.

Every run records its spans in a ``SpanRecorder`` whether or not OpenTelemetry is installed. When
the ``opentelemetry`` API is importable, the same spans are also emitted through it, so any OTel
exporter can collect them. The recorder's ``summary`` (counts, tokens, models, errors, and a
SHA-256 digest over the spans with timings left out) is what the run record writes into the task
ledger's ``task_close`` entry; the ledger never gets a second, competing span store.
"""

from __future__ import annotations

import contextlib
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional

from ._middleware import (
    AgentContext,
    AgentMiddleware,
    CallNext,
    ChatContext,
    ChatMiddleware,
    FunctionInvocationContext,
    FunctionMiddleware,
)
from ._types import AgentResponse, ChatResponse, sha256_json

# OpenTelemetry GenAI semantic-convention attributes (names as in the source's OtelAttr).
OPERATION = "gen_ai.operation.name"
PROVIDER_NAME = "gen_ai.provider.name"
REQUEST_MODEL = "gen_ai.request.model"
RESPONSE_MODEL = "gen_ai.response.model"
FINISH_REASONS = "gen_ai.response.finish_reasons"
INPUT_TOKENS = "gen_ai.usage.input_tokens"
OUTPUT_TOKENS = "gen_ai.usage.output_tokens"
TOOL_NAME = "gen_ai.tool.name"
TOOL_CALL_ID = "gen_ai.tool.call.id"
AGENT_NAME = "gen_ai.agent.name"
AGENT_ID = "gen_ai.agent.id"
CONVERSATION_ID = "gen_ai.conversation.id"

OP_INVOKE_AGENT = "invoke_agent"
OP_CHAT = "chat"
OP_EXECUTE_TOOL = "execute_tool"

TRACER_NAME = "osiris.runtime"


def otel_tracer() -> Any:
    """The OpenTelemetry tracer for the runtime, or None when the API is not installed."""
    try:
        from opentelemetry import trace  # type: ignore[import-not-found]
    except ImportError:
        return None
    return trace.get_tracer(TRACER_NAME)


@dataclass
class SpanRecord:
    name: str
    operation: str
    attributes: Dict[str, Any] = field(default_factory=dict)
    start_ns: int = 0
    end_ns: int = 0
    status: str = "OK"
    error: str = ""

    @property
    def duration_ms(self) -> float:
        return (self.end_ns - self.start_ns) / 1e6 if self.end_ns else 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "operation": self.operation, "attributes": dict(self.attributes),
                "status": self.status, "error": self.error, "duration_ms": round(self.duration_ms, 3)}

    def digest_body(self) -> Dict[str, Any]:
        """The span without timings: identical runs give identical digests."""
        return {"name": self.name, "operation": self.operation, "attributes": dict(sorted(self.attributes.items())),
                "status": self.status, "error": self.error}


class SpanRecorder:
    """Collects the spans of one run, and mirrors them to OpenTelemetry when a tracer is given."""

    def __init__(self, tracer: Any = None) -> None:
        self.tracer = tracer
        self.spans: List[SpanRecord] = []

    @contextlib.contextmanager
    def span(self, name: str, operation: str, attributes: Optional[Dict[str, Any]] = None) -> Iterator[SpanRecord]:
        record = SpanRecord(name, operation, {OPERATION: operation, **(attributes or {})}, start_ns=time.monotonic_ns())
        otel_cm = self.tracer.start_as_current_span(
            name, record_exception=False, set_status_on_exception=False
        ) if self.tracer is not None else contextlib.nullcontext()
        with otel_cm as otel_span:
            try:
                yield record
            except BaseException as exc:
                record.status = "ERROR"
                record.error = type(exc).__name__
                if otel_span is not None:
                    otel_span.add_event("exception", {"exception.type": record.error})
                raise
            finally:
                record.end_ns = time.monotonic_ns()
                self.spans.append(record)
                if otel_span is not None:
                    for key, value in record.attributes.items():
                        if isinstance(value, (str, bool, int, float)):
                            otel_span.set_attribute(key, value)
                        elif isinstance(value, (list, tuple)) and all(isinstance(v, str) for v in value):
                            otel_span.set_attribute(key, list(value))
                    if record.status == "ERROR":
                        from opentelemetry.trace import Status, StatusCode  # type: ignore[import-not-found]
                        otel_span.set_status(Status(StatusCode.ERROR, record.error))

    def to_dicts(self) -> List[Dict[str, Any]]:
        return [s.to_dict() for s in self.spans]

    def digest(self) -> str:
        return sha256_json([s.digest_body() for s in self.spans])

    def summary(self) -> Dict[str, Any]:
        counts: Dict[str, int] = {}
        input_tokens = output_tokens = 0
        models = set()
        for s in self.spans:
            counts[s.operation] = counts.get(s.operation, 0) + 1
            if s.operation == OP_CHAT:
                input_tokens += int(s.attributes.get(INPUT_TOKENS) or 0)
                output_tokens += int(s.attributes.get(OUTPUT_TOKENS) or 0)
                if s.attributes.get(RESPONSE_MODEL):
                    models.add(str(s.attributes[RESPONSE_MODEL]))
        return {"spans": len(self.spans), "by_operation": dict(sorted(counts.items())),
                "errors": sum(1 for s in self.spans if s.status == "ERROR"),
                "input_tokens": input_tokens, "output_tokens": output_tokens,
                "response_models": sorted(models), "sha256": self.digest()}


def _usage_attributes(usage: Any, record: SpanRecord) -> None:
    if usage is None:
        return
    if usage.input_token_count is not None:
        record.attributes[INPUT_TOKENS] = usage.input_token_count
    if usage.output_token_count is not None:
        record.attributes[OUTPUT_TOKENS] = usage.output_token_count


class TelemetryAgentMiddleware(AgentMiddleware):
    async def process(self, context: AgentContext, call_next: CallNext) -> None:
        attrs = {AGENT_NAME: context.run.agent_name, AGENT_ID: getattr(context.agent, "id", ""),
                 "osiris.run_id": context.run.run_id}
        if context.session is not None:
            attrs[CONVERSATION_ID] = context.session.session_id
        with context.run.recorder.span(f"{OP_INVOKE_AGENT} {context.run.agent_name}", OP_INVOKE_AGENT, attrs) as rec:
            await call_next()
            result = context.result
            if isinstance(result, AgentResponse):
                _usage_attributes(result.usage, rec)
                rec.attributes["osiris.status"] = result.status


class TelemetryChatMiddleware(ChatMiddleware):
    async def process(self, context: ChatContext, call_next: CallNext) -> None:
        requested = context.options.get("model") or getattr(context.client, "model_id", "") or ""
        attrs = {PROVIDER_NAME: getattr(context.client, "provider_name", "") or "", REQUEST_MODEL: requested}
        with context.run.recorder.span(f"{OP_CHAT} {requested}".strip(), OP_CHAT, attrs) as rec:
            await call_next()
            result = context.result
            if isinstance(result, ChatResponse):
                _usage_attributes(result.usage, rec)
                rec.attributes[RESPONSE_MODEL] = result.model_id
                rec.attributes[FINISH_REASONS] = [result.finish_reason]


class TelemetryFunctionMiddleware(FunctionMiddleware):
    async def process(self, context: FunctionInvocationContext, call_next: CallNext) -> None:
        name = context.function.name
        attrs = {TOOL_NAME: name, TOOL_CALL_ID: context.call_id}
        with context.run.recorder.span(f"{OP_EXECUTE_TOOL} {name}", OP_EXECUTE_TOOL, attrs) as rec:
            await call_next()
            refusal = getattr(context.result, "refusal_reason", "")
            if refusal:
                rec.attributes["osiris.refused"] = True
