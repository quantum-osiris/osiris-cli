"""A scripted chat client for tests and offline demos. No network, no model."""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Union

from ._clients import ChatClient
from ._types import (
    FINISH_STOP,
    FINISH_TOOL_CALLS,
    ROLE_ASSISTANT,
    ChatResponse,
    Content,
    Message,
    UsageDetails,
)

Responder = Callable[[Sequence[Message], Sequence[Any], Mapping[str, Any]], ChatResponse]
Script = Union[ChatResponse, str, Responder]


def text_response(text: str, *, model_id: str = "fake-model", usage: Optional[UsageDetails] = None) -> ChatResponse:
    return ChatResponse([Message(ROLE_ASSISTANT, [Content.from_text(text)])], model_id=model_id,
                        finish_reason=FINISH_STOP, usage=usage or UsageDetails(10, 5))


def call_response(name: str, arguments: Optional[Mapping[str, Any]] = None, *, call_id: str = "call_1",
                  model_id: str = "fake-model", text: str = "") -> ChatResponse:
    contents = [Content.from_text(text)] if text else []
    contents.append(Content.from_function_call(call_id, name, dict(arguments or {})))
    return ChatResponse([Message(ROLE_ASSISTANT, contents)], model_id=model_id, finish_reason=FINISH_TOOL_CALLS,
                        usage=UsageDetails(10, 5))


class FakeChatClient(ChatClient):
    """Returns scripted responses in order. A script item may be a ``ChatResponse``, a string (a
    text answer) or a function ``(messages, tools, options) -> ChatResponse``. Every call is kept in
    ``calls`` so tests can check what the model was sent."""

    provider_name = "fake"

    def __init__(self, script: Sequence[Script], *, model_id: str = "fake-model", repeat_last: bool = False) -> None:
        self.script = list(script)
        self.model_id = model_id
        self.repeat_last = repeat_last
        self.calls: List[Dict[str, Any]] = []

    async def get_response(self, messages: Sequence[Message], *, tools: Sequence[Any] = (),
                           options: Optional[Mapping[str, Any]] = None) -> ChatResponse:
        self.calls.append({"messages": list(messages), "tools": [t.name for t in tools], "options": dict(options or {})})
        if not self.script:
            raise AssertionError("FakeChatClient ran out of scripted responses")
        item = self.script[0] if (self.repeat_last and len(self.script) == 1) else self.script.pop(0)
        if isinstance(item, ChatResponse):
            return item
        if isinstance(item, str):
            return text_response(item, model_id=self.model_id)
        return item(messages, tools, dict(options or {}))
