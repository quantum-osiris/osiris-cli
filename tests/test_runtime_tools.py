"""Tool schemas, argument validation and invocation in osiris_cli.runtime."""

from __future__ import annotations

import enum
from typing import Annotated, Any, Dict, List, Literal, Optional, Sequence, Tuple

import pytest

from osiris_cli.providers.schema_guard import SchemaError
from osiris_cli.providers.tool_shim import to_gemini, to_openai
from osiris_cli.runtime import FunctionTool, InvocationConfig, ToolArgumentError, ToolError, tool
from osiris_cli.runtime._tools import normalize_tools, type_to_schema
from tests.runtime_support import run


class Color(enum.Enum):
    RED = "red"
    BLUE = "blue"


def test_schema_from_type_hints():
    @tool
    def search(query: Annotated[str, "what to look for"], limit: int = 5, tags: Optional[List[str]] = None,
               mode: Literal["fast", "exact"] = "fast", color: Color = Color.RED, weights: Dict[str, float] = None,
               strict: bool = False) -> str:
        """Search the notes."""
        return query

    p = search.parameters
    assert p["type"] == "object" and p["additionalProperties"] is False
    assert p["required"] == ["query"]
    assert p["properties"]["query"] == {"type": "string", "description": "what to look for"}
    assert p["properties"]["limit"] == {"type": "integer", "default": 5}
    assert p["properties"]["tags"]["type"] == ["array", "null"]
    assert p["properties"]["tags"]["items"] == {"type": "string"}
    assert p["properties"]["mode"]["enum"] == ["fast", "exact"]
    assert p["properties"]["color"]["enum"] == ["red", "blue"]
    assert p["properties"]["weights"]["additionalProperties"] == {"type": "number"}
    assert p["properties"]["strict"] == {"type": "boolean", "default": False}
    assert search.description == "Search the notes."
    assert to_openai([search.spec])[0]["function"]["name"] == "search"
    assert to_gemini([search.spec])[0]["functionDeclarations"][0]["parameters"]["type"] == "OBJECT"


def test_tuples_and_sequences():
    assert type_to_schema(Tuple[int, int]) == {"type": "array", "minItems": 2, "maxItems": 2, "items": {"type": "integer"}}
    assert type_to_schema(Tuple[str, ...]) == {"type": "array", "items": {"type": "string"}}
    assert type_to_schema(Sequence[float]) == {"type": "array", "items": {"type": "number"}}
    with pytest.raises(TypeError):
        type_to_schema(Tuple[int, str])


def test_optional_literal_allows_none():
    schema = type_to_schema(Optional[Literal["a", "b"]])
    assert schema["type"] == ["string", "null"] and None in schema["enum"]


@pytest.mark.parametrize("bad", ["no_hint", "var_args", "no_doc", "bad_name"])
def test_tools_that_cannot_be_described_exactly_are_refused(bad):
    def no_hint(x):
        """Has no hint."""
        return x

    def var_args(*xs: int) -> int:
        """Varargs."""
        return 0

    def no_doc(x: int) -> int:
        return x

    with pytest.raises((TypeError, ToolError, SchemaError)):
        if bad == "no_hint":
            FunctionTool(no_hint)
        elif bad == "var_args":
            FunctionTool(var_args)
        elif bad == "no_doc":
            FunctionTool(no_doc)
        else:
            FunctionTool(no_doc, name="bad name!", description="x")


def test_declarations_must_be_consistent():
    def write_file(path: str, text: str) -> int:
        """Write text to a file."""
        return len(text)

    with pytest.raises(ToolError):
        FunctionTool(write_file, write_params=("path",))  # writes without the 'write' effect
    with pytest.raises(ToolError):
        FunctionTool(write_file, effects=("write",), write_params=("missing",))
    with pytest.raises(ToolError):
        FunctionTool(write_file, effects=("teleport",))
    with pytest.raises(ToolError):
        FunctionTool(write_file, approval_mode="sometimes")
    ok = FunctionTool(write_file, effects=("write",), write_params=("path",), approval_mode="always_require")
    assert ok.effects == ("write",) and ok.write_params == ("path",)


def test_arguments_are_validated_before_the_function_runs():
    calls = []

    @tool
    def add(a: int, b: int) -> int:
        """Add two integers."""
        calls.append((a, b))
        return a + b

    assert run(add.invoke({"a": 2, "b": 3})) == 5
    with pytest.raises(ToolArgumentError):
        run(add.invoke({"a": "2", "b": 3}))
    with pytest.raises(ToolArgumentError):
        run(add.invoke({"a": 1}))
    with pytest.raises(ToolArgumentError):
        run(add.invoke({"a": 1, "b": 2, "c": 3}))
    assert calls == [(2, 3)]


def test_async_tools_are_awaited():
    @tool
    async def echo(text: str) -> str:
        """Echo the text."""
        return text * 2

    assert run(echo.invoke({"text": "ab"})) == "abab"


def test_duplicate_tool_names_are_refused():
    def a(x: int) -> int:
        """A."""
        return x

    with pytest.raises(ToolError):
        normalize_tools([a, FunctionTool(a)])


def test_invocation_config_limits_must_be_sane():
    with pytest.raises(ValueError):
        InvocationConfig(max_iterations=0)
    with pytest.raises(ValueError):
        InvocationConfig(max_duration_seconds=0)
    assert InvocationConfig().include_detailed_errors is False


def test_explicit_parameters_are_schema_checked():
    def f(**kwargs: Any) -> int:
        """Anything."""
        return 0

    with pytest.raises(SchemaError):
        FunctionTool(f, parameters={"type": "object", "properties": {"x": {"type": "string", "format": "date"}}})
