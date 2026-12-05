# Portions adapted from microsoft/agent-framework@567e4d458b59b83ac9b19088a43a2853094c6df1
# python/packages/core/agent_framework/_types.py (Message, Content, UsageDetails, ChatResponse,
# AgentResponse and their streaming updates). MIT License, Copyright (c) Microsoft Corporation.
# See THIRD_PARTY_NOTICES.md and PORT_MAP.md.
"""Typed messages and content for the OSIRIS runtime.

A conversation is a list of ``Message`` objects; each message holds ``Content`` items of one of five
kinds: text, a model's function call, a function result, an error, or token usage. Everything is a
plain dataclass that serializes to canonical JSON, so a prompt or a response can be hashed into a
ledger entry byte-for-byte the same on Node Alpha and Node Beta.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Union

ROLE_SYSTEM = "system"
ROLE_USER = "user"
ROLE_ASSISTANT = "assistant"
ROLE_TOOL = "tool"
ROLES = (ROLE_SYSTEM, ROLE_USER, ROLE_ASSISTANT, ROLE_TOOL)

CONTENT_TEXT = "text"
CONTENT_FUNCTION_CALL = "function_call"
CONTENT_FUNCTION_RESULT = "function_result"
CONTENT_ERROR = "error"
CONTENT_USAGE = "usage"
CONTENT_TYPES = (CONTENT_TEXT, CONTENT_FUNCTION_CALL, CONTENT_FUNCTION_RESULT, CONTENT_ERROR, CONTENT_USAGE)

FINISH_STOP = "stop"
FINISH_LENGTH = "length"
FINISH_TOOL_CALLS = "tool_calls"
FINISH_ERROR = "error"
FINISH_REASONS = (FINISH_STOP, FINISH_LENGTH, FINISH_TOOL_CALLS, FINISH_ERROR)


def canonical_json(value: Any) -> str:
    """Sorted keys, no spaces, UTF-8 kept: the bytes every digest in the runtime is taken over."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=_jsonable)


def sha256_json(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _jsonable(value: Any) -> Any:
    """Fallback for values json cannot encode: dataclasses with ``to_dict``, then their repr."""
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return to_dict()
    if isinstance(value, (set, frozenset)):
        return sorted(_jsonable(v) if not isinstance(v, (str, int, float, bool)) else v for v in value)
    return repr(value)


@dataclass
class UsageDetails:
    """Token counts reported by a model. ``None`` means the provider did not report that count."""

    input_token_count: Optional[int] = None
    output_token_count: Optional[int] = None

    @property
    def total_token_count(self) -> Optional[int]:
        if self.input_token_count is None and self.output_token_count is None:
            return self.input_token_count
        return (self.input_token_count or 0) + (self.output_token_count or 0)

    def __add__(self, other: "UsageDetails") -> "UsageDetails":
        def add(a: Optional[int], b: Optional[int]) -> Optional[int]:
            if a is None and b is None:
                return a
            return (a or 0) + (b or 0)

        return UsageDetails(add(self.input_token_count, other.input_token_count),
                            add(self.output_token_count, other.output_token_count))

    def to_dict(self) -> Dict[str, Any]:
        return {"input_token_count": self.input_token_count, "output_token_count": self.output_token_count,
                "total_token_count": self.total_token_count}


@dataclass
class Content:
    """One item inside a message.

    ``exception`` on a function result carries the refusal or failure text the model is allowed to
    see. A Python traceback never goes here: the tool loop only fills it with exception text when
    ``InvocationConfig.include_detailed_errors`` is set.
    """

    type: str
    text: str = ""
    call_id: str = ""
    name: str = ""
    arguments: Dict[str, Any] = field(default_factory=dict)
    result: Any = None
    exception: str = ""
    usage: Optional[UsageDetails] = None
    additional_properties: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.type not in CONTENT_TYPES:
            raise ValueError(f"unknown content type {self.type!r}; expected one of {CONTENT_TYPES}")
        if self.type in (CONTENT_FUNCTION_CALL, CONTENT_FUNCTION_RESULT) and not self.call_id:
            raise ValueError(f"{self.type} content needs a call_id")
        if self.type == CONTENT_FUNCTION_CALL and not self.name:
            raise ValueError("function_call content needs a name")
        if not isinstance(self.arguments, dict):
            raise ValueError("function call arguments must be a dict")

    @classmethod
    def from_text(cls, text: str) -> "Content":
        return cls(CONTENT_TEXT, text=text)

    @classmethod
    def from_function_call(cls, call_id: str, name: str, arguments: Optional[Mapping[str, Any]] = None) -> "Content":
        return cls(CONTENT_FUNCTION_CALL, call_id=call_id, name=name, arguments=dict(arguments or {}))

    @classmethod
    def from_function_result(cls, call_id: str, result: Any = None, *, name: str = "",
                             exception: str = "") -> "Content":
        return cls(CONTENT_FUNCTION_RESULT, call_id=call_id, name=name, result=result, exception=exception)

    @classmethod
    def from_error(cls, message: str) -> "Content":
        return cls(CONTENT_ERROR, text=message)

    @classmethod
    def from_usage(cls, usage: UsageDetails) -> "Content":
        return cls(CONTENT_USAGE, usage=usage)

    @property
    def is_error_result(self) -> bool:
        return self.type == CONTENT_FUNCTION_RESULT and bool(self.exception)

    def result_text(self) -> str:
        """What a provider is sent for a function result: the refusal/error text, or the result."""
        if self.exception:
            return self.exception
        if isinstance(self.result, str):
            return self.result
        return canonical_json(self.result)

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"type": self.type}
        if self.text:
            out["text"] = self.text
        if self.call_id:
            out["call_id"] = self.call_id
        if self.name:
            out["name"] = self.name
        if self.type == CONTENT_FUNCTION_CALL:
            out["arguments"] = self.arguments
        if self.type == CONTENT_FUNCTION_RESULT:
            out["result"] = self.result
        if self.exception:
            out["exception"] = self.exception
        if self.usage is not None:
            out["usage"] = self.usage.to_dict()
        if self.additional_properties:
            out["additional_properties"] = self.additional_properties
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Content":
        usage = data.get("usage")
        return cls(
            type=data["type"], text=data.get("text", ""), call_id=data.get("call_id", ""),
            name=data.get("name", ""), arguments=dict(data.get("arguments") or {}), result=data.get("result"),
            exception=data.get("exception", ""),
            usage=UsageDetails(usage.get("input_token_count"), usage.get("output_token_count")) if usage else None,
            additional_properties=dict(data.get("additional_properties") or {}),
        )


@dataclass
class Message:
    role: str
    contents: List[Content] = field(default_factory=list)
    author_name: str = ""
    message_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    additional_properties: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.role not in ROLES:
            raise ValueError(f"unknown role {self.role!r}; expected one of {ROLES}")
        if isinstance(self.contents, str):
            self.contents = [Content.from_text(self.contents)]
        for c in self.contents:
            if not isinstance(c, Content):
                raise TypeError(f"message contents must be Content, got {type(c).__name__}")

    @classmethod
    def system(cls, text: str) -> "Message":
        return cls(ROLE_SYSTEM, [Content.from_text(text)])

    @classmethod
    def user(cls, text: str) -> "Message":
        return cls(ROLE_USER, [Content.from_text(text)])

    @classmethod
    def assistant(cls, text: str) -> "Message":
        return cls(ROLE_ASSISTANT, [Content.from_text(text)])

    @property
    def text(self) -> str:
        return "".join(c.text for c in self.contents if c.type == CONTENT_TEXT)

    @property
    def function_calls(self) -> List[Content]:
        return [c for c in self.contents if c.type == CONTENT_FUNCTION_CALL]

    @property
    def function_results(self) -> List[Content]:
        return [c for c in self.contents if c.type == CONTENT_FUNCTION_RESULT]

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"role": self.role, "contents": [c.to_dict() for c in self.contents],
                               "message_id": self.message_id}
        if self.author_name:
            out["author_name"] = self.author_name
        if self.additional_properties:
            out["additional_properties"] = self.additional_properties
        return out

    def content_dict(self) -> Dict[str, Any]:
        """What the message says, without its random id: the form that prompt digests use."""
        return {"role": self.role, "contents": [c.to_dict() for c in self.contents]}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Message":
        return cls(role=data["role"], contents=[Content.from_dict(c) for c in data.get("contents", [])],
                   author_name=data.get("author_name", ""), message_id=data.get("message_id") or uuid.uuid4().hex,
                   additional_properties=dict(data.get("additional_properties") or {}))


MessageInput = Union[None, str, Message, Sequence[Union[str, Message]]]


def normalize_messages(messages: MessageInput) -> List[Message]:
    """A string, a message, or a list of either -> a fresh list of messages (strings are user turns)."""
    if messages is None:
        return []
    if isinstance(messages, (str, Message)):
        messages = [messages]
    out: List[Message] = []
    for m in messages:
        if isinstance(m, str):
            out.append(Message.user(m))
        elif isinstance(m, Message):
            out.append(m)
        else:
            raise TypeError(f"expected str or Message, got {type(m).__name__}")
    return out


def _assistant_text(messages: Iterable[Message]) -> str:
    return "\n".join(m.text for m in messages if m.role == ROLE_ASSISTANT and m.text)


@dataclass
class ChatResponse:
    """One model call's answer."""

    messages: List[Message] = field(default_factory=list)
    model_id: str = ""
    finish_reason: str = FINISH_STOP
    usage: UsageDetails = field(default_factory=UsageDetails)
    response_id: str = ""

    @property
    def text(self) -> str:
        return _assistant_text(self.messages)

    @property
    def function_calls(self) -> List[Content]:
        return [c for m in self.messages for c in m.function_calls]

    def to_dict(self) -> Dict[str, Any]:
        return {"messages": [m.content_dict() for m in self.messages], "model_id": self.model_id,
                "finish_reason": self.finish_reason, "usage": self.usage.to_dict()}


@dataclass
class ChatResponseUpdate:
    """One streamed chunk of a model call."""

    contents: List[Content] = field(default_factory=list)
    role: str = ROLE_ASSISTANT
    model_id: str = ""
    finish_reason: Optional[str] = None

    @property
    def text(self) -> str:
        return "".join(c.text for c in self.contents if c.type == CONTENT_TEXT)


@dataclass
class AgentResponse:
    """What one agent run produced.

    ``status`` is the run's terminal state as written to the task ledger (SUCCESS, BLOCKED,
    STOPPED_BUDGET or ERROR). ``governance`` holds what the governance stack decided about the run
    (evidence firewall decision, refusals, provenance); ``telemetry`` holds the run's spans.
    """

    messages: List[Message] = field(default_factory=list)
    agent_name: str = ""
    run_id: str = ""
    usage: UsageDetails = field(default_factory=UsageDetails)
    finish_reason: str = FINISH_STOP
    model_id: str = ""
    status: str = "SUCCESS"
    governance: Dict[str, Any] = field(default_factory=dict)
    telemetry: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def text(self) -> str:
        return _assistant_text(self.messages)

    def to_dict(self) -> Dict[str, Any]:
        return {"messages": [m.to_dict() for m in self.messages], "agent_name": self.agent_name,
                "run_id": self.run_id, "usage": self.usage.to_dict(), "finish_reason": self.finish_reason,
                "model_id": self.model_id, "status": self.status, "governance": self.governance}


@dataclass
class AgentResponseUpdate:
    contents: List[Content] = field(default_factory=list)
    role: str = ROLE_ASSISTANT
    agent_name: str = ""
    message_id: str = ""
    run_id: str = ""

    @property
    def text(self) -> str:
        return "".join(c.text for c in self.contents if c.type == CONTENT_TEXT)
