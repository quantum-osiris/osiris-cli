"""ACT-14/15/16: deterministic proposal compiler — schema, confinement, pre-image,
exact anchor, AST, byte-identical determinism, and revision-bound grants."""

import hashlib
import json
import pathlib

import pytest

from osiris_cli import engineering_proposal as ep


SOURCE = "def add(a, b):\n    return a - b\n"
ANCHOR = "    return a - b"
REPLACEMENT = "    return a + b"


def make_ws(tmp_path) -> pathlib.Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "mod.py").write_text(SOURCE, encoding="utf-8")
    return ws


def make_ir(ws: pathlib.Path, **edit_overrides) -> dict:
    edit = {"operation": "replace_exact", "path": "mod.py",
            "preimage_sha256": hashlib.sha256((ws / "mod.py").read_bytes()).hexdigest(),
            "anchor": ANCHOR, "replacement": REPLACEMENT}
    edit.update(edit_overrides)
    return {"schema": ep.PROPOSAL_SCHEMA, "objective": "fix add", "workspace": str(ws),
            "edits": [edit], "verification": {"profile": "pytest-targeted"}}


def test_valid_ir_compiles_and_applies(tmp_path):
    ws = make_ws(tmp_path)
    compiled = ep.compile_proposal(make_ir(ws), str(ws))
    assert compiled.edits[0].anchor_occurrences == 1
    assert compiled.edits[0].post_image_sha256 == hashlib.sha256(
        b"def add(a, b):\n    return a + b\n").hexdigest()
    assert "-    return a - b" in compiled.patches["mod.py"]
    assert "+    return a + b" in compiled.patches["mod.py"]
    applied = ep.apply_compiled(compiled)
    assert (ws / "mod.py").read_text() == "def add(a, b):\n    return a + b\n"
    assert applied["files"]["mod.py"]["post_image_sha256"] == compiled.edits[0].post_image_sha256


def test_same_ir_and_preimage_compile_byte_identical(tmp_path):
    ws = make_ws(tmp_path)
    ir = make_ir(ws)
    first = ep.compile_proposal(ir, str(ws))
    second = ep.compile_proposal(json.loads(json.dumps(ir)), str(ws))
    assert first.artifact_sha256 == second.artifact_sha256
    assert first.patches == second.patches
    assert first.artifact == second.artifact


def test_stale_preimage_is_rejected(tmp_path):
    ws = make_ws(tmp_path)
    ir = make_ir(ws, preimage_sha256="0" * 64)
    with pytest.raises(ep.ProposalError) as exc:
        ep.compile_proposal(ir, str(ws))
    assert exc.value.code == "STALE_PREIMAGE"


def test_ambiguous_anchor_is_rejected(tmp_path):
    ws = make_ws(tmp_path)
    (ws / "mod.py").write_text("x = 1\nx = 1\n", encoding="utf-8")
    ir = make_ir(ws, anchor="x = 1", replacement="x = 2")
    with pytest.raises(ep.ProposalError) as exc:
        ep.compile_proposal(ir, str(ws))
    assert exc.value.code == "ANCHOR_AMBIGUOUS"
    (ws / "mod.py").write_text("x = 2\n", encoding="utf-8")
    ir = make_ir(ws, anchor="not present", replacement="x = 3")
    with pytest.raises(ep.ProposalError) as exc:
        ep.compile_proposal(ir, str(ws))
    assert exc.value.code == "ANCHOR_AMBIGUOUS"


def test_empty_edit_is_rejected(tmp_path):
    ws = make_ws(tmp_path)
    ir = make_ir(ws, replacement=ANCHOR)
    with pytest.raises(ep.ProposalError) as exc:
        ep.compile_proposal(ir, str(ws))
    assert exc.value.code == "EMPTY_EDIT"


def test_unparseable_post_image_is_rejected(tmp_path):
    ws = make_ws(tmp_path)
    ir = make_ir(ws, replacement="    return (a + b")
    with pytest.raises(ep.ProposalError) as exc:
        ep.compile_proposal(ir, str(ws))
    assert exc.value.code == "BAD_AST"


def test_traversal_and_symlink_escapes_are_rejected(tmp_path):
    ws = make_ws(tmp_path)
    for bad in ("../mod.py", "/etc/passwd", "a/../../mod.py"):
        ir = make_ir(ws, path=bad)
        with pytest.raises(ep.ProposalError) as exc:
            ep.compile_proposal(ir, str(ws))
        assert exc.value.code in ("BAD_PATH", "PATH_ESCAPE", "FORBIDDEN_PATH")
    outside = tmp_path / "outside.py"
    outside.write_text("x = 1\n", encoding="utf-8")
    (ws / "link.py").symlink_to(outside)
    ir = make_ir(ws, path="link.py")
    with pytest.raises(ep.ProposalError) as exc:
        ep.compile_proposal(ir, str(ws))
    assert exc.value.code == "SYMLINK_ESCAPE"


def test_unknown_operation_field_and_profile_are_rejected(tmp_path):
    ws = make_ws(tmp_path)
    with pytest.raises(ep.ProposalError) as exc:
        ep.parse_proposal(json.dumps(make_ir(ws, operation="fuzzy_rewrite")))
    assert exc.value.code == "UNKNOWN_OPERATION"
    ir = make_ir(ws)
    ir["verification"]["profile"] = "deploy-to-prod"
    with pytest.raises(ep.ProposalError) as exc:
        ep.parse_proposal(json.dumps(ir))
    assert exc.value.code == "UNKNOWN_PROFILE"
    ir = make_ir(ws)
    ir["extra"] = 1
    with pytest.raises(ep.ProposalError) as exc:
        ep.parse_proposal(json.dumps(ir))
    assert exc.value.code == "UNKNOWN_FIELD"


def test_duplicate_json_keys_are_rejected():
    with pytest.raises(ep.ProposalError) as exc:
        ep.parse_proposal('{"schema": "osiris.engineering.proposal/v1", "schema": "x"}')
    assert exc.value.code == "DUPLICATE_FIELD"


def test_non_json_and_non_object_proposals_are_rejected():
    for raw in ("", "not json", "[1,2]", '"text"', "42"):
        with pytest.raises(ep.ProposalError):
            ep.parse_proposal(raw)


def test_grant_is_bound_to_artifact_and_revision(tmp_path):
    ws = make_ws(tmp_path)
    compiled = ep.compile_proposal(make_ir(ws), str(ws))
    grant_a = ep.grant_for("op-1", compiled, max_attempts=2)
    assert grant_a["artifact_sha256"] == compiled.artifact_sha256
    assert grant_a["prohibited_side_effects"] == list(ep.PROHIBITED_SIDE_EFFECTS)
    assert grant_a["max_attempts"] == 2
    # a materially different artifact yields a different grant digest
    other = ep.compile_proposal(make_ir(ws, replacement="    return a * b"), str(ws))
    assert ep.grant_digest(ep.grant_for("op-1", other, max_attempts=2)) != ep.grant_digest(grant_a)
    # and a different authorize id does not inherit it either
    assert ep.grant_digest(ep.grant_for("op-2", compiled, max_attempts=2)) != ep.grant_digest(grant_a)
    # retry chain keeps the parent identity
    grant_b = ep.grant_for("op-1", compiled, max_attempts=2, retry_of="lease-aaaa")
    assert grant_b["retry_of"] == "lease-aaaa"
