"""Provider-neutral tool definitions and normalized, schema-checked tool calls.

One ``ToolSpec`` is offered to every provider in that provider's own wire format:

  * OpenAI-compatible (OpenAI, Mistral, Qwen/DashScope, local servers) and Ollama:
    ``{"type": "function", "function": {"name", "description", "parameters"}}``
  * Gemini (through ``osiris_cli.gemini_gateway`` only): ``{"functionDeclarations": [...]}``

Whatever comes back (``tool_calls`` with JSON-string arguments, Ollama's dict arguments, or Gemini
``functionCall`` parts) is normalized to ``ToolCall(id, name, arguments)`` and validated against
the schema that was offered. A call to a tool that was not offered, arguments that are not a JSON
object, and arguments that fail the schema are all rejected (``ToolCallError``); nothing downstream
ever sees an unvalidated call.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from .schema_guard import SchemaError, check_schema, parse_json_text, validate

TOOL_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,63}$")
FLAVORS = ("openai", "ollama", "gemini")
# Gemini function declarations accept an OpenAPI 3.0 subset; these keys are passed through and the
# rest are enforced locally by schema_guard after the call comes back.
_GEMINI_KEYS = ("type", "description", "properties", "required", "items", "enum", "nullable",
                "minItems", "maxItems", "minimum", "maximum", "title")


class ToolCallError(ValueError):
    """A model's tool call was malformed, unknown, or failed its schema."""


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: Dict[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}})

    def __post_init__(self) -> None:
        if not TOOL_NAME_RE.match(self.name):
            raise SchemaError(f"tool name {self.name!r} must match {TOOL_NAME_RE.pattern}")
        if not self.description.strip():
            raise SchemaError(f"tool {self.name!r} needs a description")
        check_schema(self.parameters, f"#/tools/{self.name}")
        if self.parameters.get("type") != "object":
            raise SchemaError(f"tool {self.name!r}: parameters must be a JSON object schema")


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        return {"id": self.id, "name": self.name, "arguments": self.arguments}


def to_openai(specs: Sequence[ToolSpec]) -> List[Dict[str, Any]]:
    return [{"type": "function", "function": {"name": s.name, "description": s.description,
                                              "parameters": s.parameters}} for s in specs]


def to_ollama(specs: Sequence[ToolSpec]) -> List[Dict[str, Any]]:
    return to_openai(specs)


def gemini_schema(schema: Any) -> Any:
    """Down-convert a checked schema to Gemini's OpenAPI subset. Constraints Gemini cannot express
    (additionalProperties, pattern, lengths, const, ...) are dropped here and still enforced locally."""
    if isinstance(schema, bool) or not isinstance(schema, Mapping):
        return {}
    out: Dict[str, Any] = {}
    for key in _GEMINI_KEYS:
        if key in schema:
            out[key] = schema[key]
    if "const" in schema and "enum" not in out:
        out["enum"] = [schema["const"]]
    t = schema.get("type")
    if isinstance(t, list):
        non_null = [x for x in t if x != "null"]
        if len(non_null) != 1:
            raise SchemaError(f"Gemini cannot express the union type {t!r}")
        out["type"] = non_null[0]
        if "null" in t:
            out["nullable"] = True
    if isinstance(out.get("type"), str):
        out["type"] = out["type"].upper()
    if "enum" in out and "type" not in out:
        out["type"] = "STRING"
    if "properties" in schema:
        out["properties"] = {k: gemini_schema(v) for k, v in schema["properties"].items()}
    if "items" in schema:
        out["items"] = gemini_schema(schema["items"])
    return out


def to_gemini(specs: Sequence[ToolSpec]) -> List[Dict[str, Any]]:
    return [{"functionDeclarations": [{"name": s.name, "description": s.description,
                                       "parameters": gemini_schema(s.parameters)} for s in specs]}]


def wire_tools(flavor: str, specs: Sequence[ToolSpec]) -> List[Dict[str, Any]]:
    if flavor == "gemini":
        return to_gemini(specs)
    if flavor in ("openai", "ollama"):
        return to_openai(specs)
    raise ValueError(f"unknown tool flavor {flavor!r}; expected one of {FLAVORS}")


def _arguments(raw: Any, where: str) -> Dict[str, Any]:
    if isinstance(raw, str):
        try:
            raw = parse_json_text(raw) if raw.strip() else {}
        except ValueError as exc:
            raise ToolCallError(f"{where}: arguments are not valid JSON ({exc})") from None
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ToolCallError(f"{where}: arguments must be a JSON object, got {type(raw).__name__}")
    return raw


def normalize(raw_calls: Optional[Iterable[Any]], flavor: str) -> List[ToolCall]:
    """Provider tool-call payloads -> ToolCall list. Raises ToolCallError on malformed entries."""
    if flavor not in FLAVORS:
        raise ValueError(f"unknown tool flavor {flavor!r}")
    calls: List[ToolCall] = []
    for i, entry in enumerate(raw_calls or []):
        where = f"tool call {i}"
        if not isinstance(entry, Mapping):
            raise ToolCallError(f"{where}: not an object")
        if flavor == "gemini":
            fc = entry.get("functionCall") if "functionCall" in entry else entry
            if not isinstance(fc, Mapping) or not isinstance(fc.get("name"), str):
                raise ToolCallError(f"{where}: Gemini functionCall without a name")
            calls.append(ToolCall(str(fc.get("id") or f"call_{i}"), fc["name"], _arguments(fc.get("args"), where)))
            continue
        fn = entry.get("function")
        if not isinstance(fn, Mapping) or not isinstance(fn.get("name"), str):
            raise ToolCallError(f"{where}: no function name")
        calls.append(ToolCall(str(entry.get("id") or f"call_{i}"), fn["name"], _arguments(fn.get("arguments"), where)))
    return calls


def validate_calls(calls: Sequence[ToolCall], specs: Sequence[ToolSpec]) -> List[ToolCall]:
    """Return ``calls`` unchanged if every one names an offered tool and satisfies its schema."""
    offered = {s.name: s for s in specs}
    problems: List[str] = []
    for call in calls:
        spec = offered.get(call.name)
        if spec is None:
            problems.append(f"{call.id}: {call.name!r} was not offered (offered: {sorted(offered)})")
            continue
        problems.extend(f"{call.id} {call.name}: {err}" for err in validate(call.arguments, spec.parameters))
    if problems:
        raise ToolCallError("; ".join(problems))
    return list(calls)


def tool_result_message(call: ToolCall, result: Any) -> Dict[str, Any]:
    """A provider-neutral ``tool`` message carrying a deterministic tool's JSON result."""
    return {"role": "tool", "name": call.name, "tool_call_id": call.id,
            "content": json.dumps(result, sort_keys=True, ensure_ascii=False)}
