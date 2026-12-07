# Portions adapted from microsoft/agent-framework@567e4d458b59b83ac9b19088a43a2853094c6df1
# python/packages/core/agent_framework/_tools.py (FunctionTool, the @tool decorator, approval_mode,
# schema-checked arguments and FunctionInvocationConfiguration). MIT License, Copyright (c)
# Microsoft Corporation. See THIRD_PARTY_NOTICES.md and PORT_MAP.md.
"""Tools a model may call.

``@tool`` turns a typed Python function into a ``FunctionTool``: the JSON schema comes from the type
hints (no pydantic), is checked by ``osiris_cli.providers.schema_guard`` so no keyword is silently
ignored, and is offered to providers through ``osiris_cli.providers.tool_shim``. Every call's
arguments are validated against that schema before the function runs.

OSIRIS additions to the source's tool model, which the governance stack enforces:

* ``effects`` declares what the tool does: ``none``, ``read``, ``write``, ``exec``, ``network`` or
  ``hardware``. A run's permissions decide which effects it may use.
* ``path_params`` / ``write_params`` name the arguments that are file paths (read or written), so
  their values can be confined to the workspace, kept off credential files and, for writes, off
  governance-protected files.
* ``code_params`` name arguments that carry Python source, which must pass the SYS-025 AST firewall.
"""

from __future__ import annotations

import asyncio
import enum
import inspect
import typing
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from osiris_cli.providers.schema_guard import check_schema, validate
from osiris_cli.providers.tool_shim import TOOL_NAME_RE, ToolSpec

APPROVAL_NEVER = "never_require"
APPROVAL_ALWAYS = "always_require"
APPROVAL_MODES = (APPROVAL_NEVER, APPROVAL_ALWAYS)

EFFECTS = ("none", "read", "write", "exec", "network", "hardware")


class ToolError(Exception):
    """A tool was declared or called incorrectly."""


class ToolArgumentError(ToolError):
    """The model's arguments failed the tool's schema. The message is safe to show the model."""


@dataclass
class InvocationConfig:
    """Limits on the tool loop of one run (the source's FunctionInvocationConfiguration).

    ``max_iterations`` caps model round-trips that may call tools; ``max_function_calls`` caps tool
    executions across the run; ``max_duration_seconds`` caps the loop's wall time. When a limit or
    ``max_consecutive_errors`` is reached the loop stops offering tools and asks the model for a
    plain answer. The task budget from ``task_context`` applies on top of these.
    ``include_detailed_errors`` is off by default because exception text can carry secrets."""

    max_iterations: int = 10
    max_function_calls: Optional[int] = None
    max_duration_seconds: Optional[float] = None
    max_consecutive_errors: int = 3
    terminate_on_unknown_calls: bool = False
    include_detailed_errors: bool = False

    def __post_init__(self) -> None:
        if self.max_iterations < 1:
            raise ValueError("max_iterations must be at least 1")
        if self.max_function_calls is not None and self.max_function_calls < 0:
            raise ValueError("max_function_calls cannot be negative")
        if self.max_duration_seconds is not None and self.max_duration_seconds <= 0:
            raise ValueError("max_duration_seconds must be positive")
        if self.max_consecutive_errors < 1:
            raise ValueError("max_consecutive_errors must be at least 1")


_PRIMITIVES = {str: "string", int: "integer", float: "number", bool: "boolean"}
_ARRAYS = (list, tuple, set, frozenset)


def _strip_optional(tp: Any) -> Tuple[Any, bool]:
    origin = typing.get_origin(tp)
    if origin is typing.Union:
        args = typing.get_args(tp)
        non_none = [a for a in args if a is not type(None)]
        if len(non_none) < len(args):
            if len(non_none) == 1:
                return non_none[0], True
            return typing.Union[tuple(non_none)], True
    return tp, False


def type_to_schema(tp: Any) -> Dict[str, Any]:
    """JSON schema for a type hint. Raises TypeError for a hint it cannot express exactly."""
    origin = typing.get_origin(tp)
    args = typing.get_args(tp)
    if origin is typing.Annotated:
        schema = type_to_schema(args[0])
        for meta in args[1:]:
            if isinstance(meta, str):
                schema["description"] = meta
            elif isinstance(meta, Mapping):
                schema.update(meta)
        return schema
    base, optional = _strip_optional(tp)
    if optional:
        schema = type_to_schema(base)
        if isinstance(schema.get("type"), str):
            schema["type"] = [schema["type"], "null"]
        elif "anyOf" in schema:
            schema["anyOf"] = list(schema["anyOf"]) + [{"type": "null"}]
        else:
            schema["nullable"] = True
        if "enum" in schema and None not in schema["enum"]:
            schema["enum"] = list(schema["enum"]) + [None]
        return schema
    if origin is typing.Union:
        return {"anyOf": [type_to_schema(a) for a in args]}
    if origin is typing.Literal:
        values = list(args)
        kinds = {type(v) for v in values}
        schema = {"enum": values}
        if len(kinds) == 1 and next(iter(kinds)) in _PRIMITIVES:
            schema["type"] = _PRIMITIVES[next(iter(kinds))]
        return schema
    if tp is Any:
        return {}
    if tp is type(None):
        return {"type": "null"}
    if isinstance(tp, type) and issubclass(tp, enum.Enum):
        values = [m.value for m in tp]
        kinds = {type(v) for v in values}
        schema = {"enum": values}
        if len(kinds) == 1 and next(iter(kinds)) in _PRIMITIVES:
            schema["type"] = _PRIMITIVES[next(iter(kinds))]
        return schema
    if tp in _PRIMITIVES:
        return {"type": _PRIMITIVES[tp]}
    container = origin or tp
    if container in _ARRAYS or (isinstance(container, type) and container.__module__ == "collections.abc"
                                and container.__name__ in ("Sequence", "MutableSequence", "Set")):
        schema = {"type": "array"}
        if container is tuple and args and not (len(args) == 2 and args[1] is Ellipsis):
            # tuple[X, X] is a fixed-length array; tuple[X, Y] has no exact JSON-schema form here
            if len(set(args)) > 1:
                raise TypeError(f"heterogeneous tuple {tp!r} cannot be expressed as a JSON array schema")
            schema["minItems"] = schema["maxItems"] = len(args)
        if args:
            schema["items"] = type_to_schema(args[0])
        if container in (set, frozenset) or getattr(container, "__name__", "") == "Set":
            schema["uniqueItems"] = True
        return schema
    if container is dict or (isinstance(container, type) and container.__module__ == "collections.abc"
             and container.__name__ in ("Mapping", "MutableMapping")):
        if args and args[0] is not str:
            raise TypeError(f"{tp!r}: JSON object keys are strings")
        schema = {"type": "object"}
        if len(args) == 2 and args[1] is not Any:
            schema["additionalProperties"] = type_to_schema(args[1])
        return schema
    raise TypeError(f"unsupported tool parameter type {tp!r}")


def _description(func: Callable[..., Any]) -> str:
    doc = inspect.getdoc(func) or ""
    return doc.split("\n\n", 1)[0].strip()


def schema_from_signature(func: Callable[..., Any]) -> Dict[str, Any]:
    """Object schema for ``func``'s parameters. Every parameter needs a type hint; *args and
    **kwargs are refused, so the schema says exactly what the function accepts."""
    signature = inspect.signature(func)
    hints = typing.get_type_hints(func, include_extras=True)
    properties: Dict[str, Any] = {}
    required: List[str] = []
    for name, param in signature.parameters.items():
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            raise TypeError(f"tool {func.__name__!r}: *args/**kwargs cannot be described to a model")
        if param.kind is inspect.Parameter.POSITIONAL_ONLY:
            raise TypeError(f"tool {func.__name__!r}: positional-only parameter {name!r} cannot be passed by name")
        if name not in hints:
            raise TypeError(f"tool {func.__name__!r}: parameter {name!r} has no type hint")
        schema = type_to_schema(hints[name])
        if param.default is inspect.Parameter.empty:
            required.append(name)
        elif isinstance(param.default, (str, int, float, bool)) or param.default is None:
            schema["default"] = param.default
        properties[name] = schema
    out: Dict[str, Any] = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        out["required"] = required
    check_schema(out, f"#/tools/{func.__name__}")
    return out


class FunctionTool:
    """A function the model may call, with its schema, approval mode and declared effects."""

    def __init__(self, func: Callable[..., Any], *, name: Optional[str] = None, description: Optional[str] = None,
                 approval_mode: str = APPROVAL_NEVER, effects: Sequence[str] = ("none",),
                 path_params: Sequence[str] = (), write_params: Sequence[str] = (),
                 code_params: Sequence[str] = (), parameters: Optional[Mapping[str, Any]] = None) -> None:
        if not callable(func):
            raise ToolError("a tool wraps a callable")
        self.func = func
        self.name = name or func.__name__
        if not TOOL_NAME_RE.match(self.name):
            raise ToolError(f"tool name {self.name!r} must match {TOOL_NAME_RE.pattern}")
        self.description = (description if description is not None else _description(func)).strip()
        if not self.description:
            raise ToolError(f"tool {self.name!r} needs a description (a docstring or description=)")
        if approval_mode not in APPROVAL_MODES:
            raise ToolError(f"approval_mode must be one of {APPROVAL_MODES}")
        self.approval_mode = approval_mode
        self.effects = tuple(effects)
        unknown = [e for e in self.effects if e not in EFFECTS]
        if unknown or not self.effects:
            raise ToolError(f"tool {self.name!r}: effects {unknown or '()'} not in {EFFECTS}")
        self.parameters: Dict[str, Any] = dict(parameters) if parameters is not None else schema_from_signature(func)
        check_schema(self.parameters, f"#/tools/{self.name}")
        self.path_params = tuple(path_params)
        self.write_params = tuple(write_params)
        self.code_params = tuple(code_params)
        props = self.parameters.get("properties", {})
        for label, names in (("path_params", self.path_params), ("write_params", self.write_params),
                             ("code_params", self.code_params)):
            for p in names:
                if p not in props:
                    raise ToolError(f"tool {self.name!r}: {label} names {p!r}, which is not a parameter")
                if props[p].get("type") not in ("string", ["string", "null"]):
                    raise ToolError(f"tool {self.name!r}: {label} entry {p!r} must be a string parameter")
        if self.write_params and "write" not in self.effects:
            raise ToolError(f"tool {self.name!r} writes {list(self.write_params)} but does not declare the 'write' effect")
        self.spec = ToolSpec(self.name, self.description, self.parameters)

    def __repr__(self) -> str:
        return f"FunctionTool({self.name!r}, effects={self.effects}, approval_mode={self.approval_mode!r})"

    def validate_arguments(self, arguments: Mapping[str, Any]) -> Dict[str, Any]:
        if not isinstance(arguments, Mapping):
            raise ToolArgumentError(f"{self.name}: arguments must be an object")
        args = dict(arguments)
        errors = validate(args, self.parameters)
        if errors:
            raise ToolArgumentError(f"{self.name}: " + "; ".join(errors))
        return args

    async def invoke(self, arguments: Mapping[str, Any]) -> Any:
        """Validate ``arguments`` and run the function; a sync function runs in a worker thread."""
        args = self.validate_arguments(arguments)
        if inspect.iscoroutinefunction(self.func):
            return await self.func(**args)
        return await asyncio.to_thread(self.func, **args)


def tool(func: Optional[Callable[..., Any]] = None, **options: Any) -> Any:
    """Decorate a typed function as a ``FunctionTool``, with or without options::

        @tool
        def add(a: int, b: int) -> int:
            '''Add two integers.'''

        @tool(effects=("read",), path_params=("path",))
        def count_lines(path: str) -> int:
            '''Count the lines in a workspace file.'''
    """
    if func is not None:
        return FunctionTool(func, **options)

    def wrap(f: Callable[..., Any]) -> FunctionTool:
        return FunctionTool(f, **options)
    return wrap


def normalize_tools(tools: Sequence[Any]) -> List[FunctionTool]:
    """FunctionTools and plain functions -> FunctionTools with unique names."""
    out: List[FunctionTool] = []
    seen = set()
    for t in tools:
        ft = t if isinstance(t, FunctionTool) else FunctionTool(t)
        if ft.name in seen:
            raise ToolError(f"two tools are named {ft.name!r}")
        seen.add(ft.name)
        out.append(ft)
    return out
