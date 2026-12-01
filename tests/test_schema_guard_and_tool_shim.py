"""schema_guard (strict JSON Schema subset) and tool_shim (provider-neutral, schema-checked tool calls)."""

import json

import pytest

from osiris_cli.providers.schema_guard import SchemaError, check_schema, json_equal, parse_json_text, validate
from osiris_cli.providers.tool_shim import (
    ToolCallError,
    ToolSpec,
    gemini_schema,
    normalize,
    to_gemini,
    to_openai,
    validate_calls,
)

PLAN = {
    "type": "object", "additionalProperties": False, "required": ["target", "steps"],
    "properties": {
        "target": {"enum": ["preview", "production"]},
        "steps": {"type": "array", "minItems": 1, "uniqueItems": True, "items": {"enum": ["pull", "deploy"]}},
        "count": {"type": "integer", "minimum": 0},
        "name": {"type": ["string", "null"], "pattern": "^[a-z]+$"},
    },
}


# ── schema_guard ──
def test_valid_instance_has_no_errors():
    check_schema(PLAN)
    assert validate({"target": "preview", "steps": ["pull", "deploy"], "count": 2, "name": None}, PLAN) == []


@pytest.mark.parametrize("instance,needle", [
    ({"steps": ["deploy"]}, "missing required property 'target'"),
    ({"target": "staging", "steps": ["deploy"]}, "is not one of"),
    ({"target": "preview", "steps": []}, "fewer than 1 items"),
    ({"target": "preview", "steps": ["deploy", "deploy"]}, "duplicate item"),
    ({"target": "preview", "steps": ["deploy"], "rm": "-rf"}, "unexpected property 'rm'"),
    ({"target": "preview", "steps": ["deploy"], "count": 1.0}, "expected integer"),
    ({"target": "preview", "steps": ["deploy"], "count": True}, "expected integer"),
    ({"target": "preview", "steps": ["deploy"], "count": -1}, "below minimum"),
    ({"target": "preview", "steps": ["deploy"], "name": "Bad Name"}, "does not match pattern"),
    ([], "expected object"),
])
def test_violations_are_reported(instance, needle):
    errors = validate(instance, PLAN)
    assert errors and any(needle in e for e in errors), errors


@pytest.mark.parametrize("schema", [
    {"type": "object", "oneOf": [{"type": "object"}]},
    {"type": "string", "format": "uri"},
    {"type": "object", "patternProperties": {".*": {"type": "string"}}},
    {"type": "tuple"},
    {"type": "string", "pattern": "("},
])
def test_unenforced_keywords_are_refused_not_ignored(schema):
    with pytest.raises(SchemaError):
        check_schema(schema)


def test_json_types_do_not_conflate_bool_and_number():
    assert not json_equal(True, 1) and json_equal(1, 1.0)
    assert validate(1, {"enum": [True]}) and not validate(True, {"enum": [True]})
    assert validate(float("nan"), {"type": "number"})


def test_parse_json_text_is_strict():
    assert parse_json_text('```json\n{"a": 1}\n```') == {"a": 1}
    for bad in ('{"a": 1, "a": 2}', '{"a": NaN}', '{"a": 1} trailing', "Here you go: {}"):
        with pytest.raises(ValueError):
            parse_json_text(bad)


# ── tool_shim ──
SPEC = ToolSpec("submit_plan", "Submit the plan.", PLAN)


def test_toolspec_rejects_bad_names_and_unenforceable_schemas():
    with pytest.raises(SchemaError):
        ToolSpec("rm -rf", "x", {"type": "object"})
    with pytest.raises(SchemaError):
        ToolSpec("ok", "x", {"type": "object", "format": "anything"})
    with pytest.raises(SchemaError):
        ToolSpec("ok", "x", {"type": "string"})


def test_wire_formats():
    assert to_openai([SPEC])[0] == {"type": "function", "function": {"name": "submit_plan", "description": "Submit the plan.",
                                                                     "parameters": PLAN}}
    decl = to_gemini([SPEC])[0]["functionDeclarations"][0]
    assert decl["name"] == "submit_plan" and decl["parameters"]["type"] == "OBJECT"
    assert "additionalProperties" not in json.dumps(decl)            # Gemini cannot express it ...
    assert decl["parameters"]["properties"]["name"] == {"type": "STRING", "nullable": True}
    with pytest.raises(SchemaError):
        gemini_schema({"type": ["string", "integer"]})


def test_normalize_every_provider_shape():
    args = {"target": "preview", "steps": ["deploy"]}
    openai = normalize([{"id": "c1", "type": "function", "function": {"name": "submit_plan", "arguments": json.dumps(args)}}], "openai")
    ollama = normalize([{"function": {"name": "submit_plan", "arguments": args}}], "ollama")
    gemini = normalize([{"functionCall": {"name": "submit_plan", "args": args}}], "gemini")
    for calls in (openai, ollama, gemini):
        assert [(c.name, c.arguments) for c in validate_calls(calls, [SPEC])] == [("submit_plan", args)]
    assert openai[0].id == "c1" and ollama[0].id == "call_0"


@pytest.mark.parametrize("raw,flavor,needle", [
    ([{"function": {"name": "submit_plan", "arguments": "{not json"}}], "openai", "not valid JSON"),
    ([{"function": {"name": "submit_plan", "arguments": "[1, 2]"}}], "openai", "must be a JSON object"),
    ([{"function": {"arguments": "{}"}}], "openai", "no function name"),
    ([{"functionCall": {"args": {}}}], "gemini", "without a name"),
])
def test_malformed_calls_are_rejected(raw, flavor, needle):
    with pytest.raises(ToolCallError, match=needle):
        normalize(raw, flavor)


def test_unoffered_tools_and_bad_arguments_are_rejected():
    calls = normalize([{"function": {"name": "run_shell", "arguments": {"cmd": "rm -rf /"}}},
                       {"function": {"name": "submit_plan", "arguments": {"target": "everywhere", "steps": ["deploy"]}}}],
                      "ollama")
    with pytest.raises(ToolCallError) as exc:
        validate_calls(calls, [SPEC])
    assert "'run_shell' was not offered" in str(exc.value) and "is not one of" in str(exc.value)
