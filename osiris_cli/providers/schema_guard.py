"""Strict JSON Schema subset validator for model output and tool-call arguments.

Model output is untrusted. A structured reply or a tool call reaches deterministic code only if it
validates against the schema that was offered with the request. Only the keywords in ``SUPPORTED``
are enforced; ``check_schema`` rejects a schema that uses any other validation keyword, so a
constraint is never silently ignored. Annotation keywords (title, description, ...) are allowed.

No third-party dependency: ``jsonschema`` is not a core requirement of osiris-cli (the Python 3.9
CI job and Termux installs run without it).

Strictness choices, all deliberate:
  * ``integer`` accepts Python ``int`` only (not ``1.0``) and ``bool`` is never a number;
  * ``number`` rejects NaN and infinities;
  * ``enum``/``const`` compare with JSON types (``True`` does not equal ``1``);
  * ``pattern`` uses ``re.search`` (JSON Schema semantics: unanchored unless the pattern anchors);
  * ``parse_json_text`` rejects duplicate keys, NaN/Infinity and trailing text.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any, List, Mapping

ANNOTATIONS = frozenset({
    "title", "description", "$schema", "$id", "$comment", "default", "examples", "deprecated",
    "readOnly", "writeOnly",
})
SUPPORTED = frozenset({
    "type", "properties", "required", "additionalProperties", "items", "enum", "const",
    "minLength", "maxLength", "pattern", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
    "minItems", "maxItems", "uniqueItems", "anyOf", "nullable",
})
JSON_TYPES = ("object", "array", "string", "number", "integer", "boolean", "null")


class SchemaError(ValueError):
    """The schema uses something this validator cannot enforce, or is malformed."""


def check_schema(schema: Any, path: str = "#") -> None:
    """Raise SchemaError unless every validation keyword in ``schema`` is enforced here."""
    if isinstance(schema, bool):
        return
    if not isinstance(schema, Mapping):
        raise SchemaError(f"{path}: a schema must be an object or a boolean")
    unknown = sorted(set(schema) - SUPPORTED - ANNOTATIONS)
    if unknown:
        raise SchemaError(f"{path}: unsupported keyword(s) {unknown}; refusing to ignore them")
    if "type" in schema:
        t = schema["type"]
        types = [t] if isinstance(t, str) else t
        if not isinstance(types, list) or not types or any(x not in JSON_TYPES for x in types):
            raise SchemaError(f"{path}/type: {t!r} is not a JSON type or list of JSON types")
    props = schema.get("properties", {})
    if not isinstance(props, Mapping):
        raise SchemaError(f"{path}/properties: must be an object")
    for key, sub in props.items():
        check_schema(sub, f"{path}/properties/{key}")
    required = schema.get("required", [])
    if not isinstance(required, list) or not all(isinstance(r, str) for r in required):
        raise SchemaError(f"{path}/required: must be a list of property names")
    extra = schema.get("additionalProperties", True)
    if not isinstance(extra, bool):
        check_schema(extra, f"{path}/additionalProperties")
    if "items" in schema:
        check_schema(schema["items"], f"{path}/items")
    if "anyOf" in schema:
        if not isinstance(schema["anyOf"], list) or not schema["anyOf"]:
            raise SchemaError(f"{path}/anyOf: must be a non-empty list")
        for i, sub in enumerate(schema["anyOf"]):
            check_schema(sub, f"{path}/anyOf/{i}")
    if "enum" in schema and (not isinstance(schema["enum"], list) or not schema["enum"]):
        raise SchemaError(f"{path}/enum: must be a non-empty list")
    for key in ("minLength", "maxLength", "minItems", "maxItems"):
        if key in schema and (not isinstance(schema[key], int) or isinstance(schema[key], bool) or schema[key] < 0):
            raise SchemaError(f"{path}/{key}: must be a non-negative integer")
    for key in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"):
        if key in schema and (isinstance(schema[key], bool) or not isinstance(schema[key], (int, float))):
            raise SchemaError(f"{path}/{key}: must be a number")
    if "pattern" in schema:
        if not isinstance(schema["pattern"], str):
            raise SchemaError(f"{path}/pattern: must be a string")
        try:
            re.compile(schema["pattern"])
        except re.error as exc:
            raise SchemaError(f"{path}/pattern: {exc}") from None
    if "nullable" in schema and not isinstance(schema["nullable"], bool):
        raise SchemaError(f"{path}/nullable: must be a boolean")


def json_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _type_ok(value: Any, wanted: str) -> bool:
    actual = json_type(value)
    if wanted == "number":
        return actual in ("integer", "number") and math.isfinite(value)
    return actual == wanted


def json_equal(a: Any, b: Any) -> bool:
    """Equality with JSON types: booleans never equal numbers; 1 equals 1.0."""
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(json_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(json_equal(a[k], b[k]) for k in a)
    return type(a) is type(b) and a == b


def validate(instance: Any, schema: Any, path: str = "$") -> List[str]:
    """Every violation of ``schema`` by ``instance``; an empty list means valid.

    Call ``check_schema`` on the schema first (``ToolSpec`` and ``UnifiedClient`` do)."""
    errors: List[str] = []
    _validate(instance, schema, path, errors)
    return errors


def _validate(value: Any, schema: Any, path: str, errors: List[str]) -> None:
    if schema is True:
        return
    if schema is False:
        errors.append(f"{path}: no value is allowed here")
        return
    if "type" in schema:
        types = [schema["type"]] if isinstance(schema["type"], str) else list(schema["type"])
        if schema.get("nullable") and "null" not in types:
            types.append("null")
        if not any(_type_ok(value, t) for t in types):
            errors.append(f"{path}: expected {' or '.join(types)}, got {json_type(value)}")
            return
    if "const" in schema and not json_equal(value, schema["const"]):
        errors.append(f"{path}: must equal {schema['const']!r}")
    if "enum" in schema and not any(json_equal(value, option) for option in schema["enum"]):
        errors.append(f"{path}: {value!r} is not one of {schema['enum']!r}")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{path}: shorter than {schema['minLength']} characters")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append(f"{path}: longer than {schema['maxLength']} characters")
        if "pattern" in schema and re.search(schema["pattern"], value) is None:
            errors.append(f"{path}: does not match pattern {schema['pattern']!r}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: below minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: above maximum {schema['maximum']}")
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            errors.append(f"{path}: not above {schema['exclusiveMinimum']}")
        if "exclusiveMaximum" in schema and value >= schema["exclusiveMaximum"]:
            errors.append(f"{path}: not below {schema['exclusiveMaximum']}")
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append(f"{path}: fewer than {schema['minItems']} items")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append(f"{path}: more than {schema['maxItems']} items")
        if schema.get("uniqueItems"):
            for i, item in enumerate(value):
                if any(json_equal(item, earlier) for earlier in value[:i]):
                    errors.append(f"{path}[{i}]: duplicate item")
        if "items" in schema:
            for i, item in enumerate(value):
                _validate(item, schema["items"], f"{path}[{i}]", errors)
    if isinstance(value, dict):
        props = schema.get("properties", {})
        for name in schema.get("required", []):
            if name not in value:
                errors.append(f"{path}: missing required property {name!r}")
        extra = schema.get("additionalProperties", True)
        for key, item in value.items():
            if key in props:
                _validate(item, props[key], f"{path}.{key}", errors)
            elif extra is False:
                errors.append(f"{path}: unexpected property {key!r}")
            elif isinstance(extra, Mapping):
                _validate(item, extra, f"{path}.{key}", errors)
    if "anyOf" in schema and not any(not validate(value, option, path) for option in schema["anyOf"]):
        errors.append(f"{path}: matches none of the anyOf alternatives")


def _reject_constant(token: str) -> Any:
    raise ValueError(f"non-finite number {token} is not JSON")


def _no_duplicate_keys(pairs: List[Any]) -> dict:
    out: dict = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate key {key!r}")
        out[key] = value
    return out


_FENCE_RE = re.compile(r"^```[A-Za-z0-9_-]*\n(.*)\n```$", re.DOTALL)


def parse_json_text(text: str) -> Any:
    """Parse a model's JSON reply strictly. One optional Markdown code fence around the whole reply
    is tolerated; anything else (prose, a second object, duplicate keys, NaN) raises ValueError."""
    body = (text or "").strip()
    fenced = _FENCE_RE.match(body)
    if fenced:
        body = fenced.group(1).strip()
    return json.loads(body, object_pairs_hook=_no_duplicate_keys, parse_constant=_reject_constant)
