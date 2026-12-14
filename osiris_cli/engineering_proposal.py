"""ACT-14/15: structured engineering proposal IR and its deterministic compiler.

The model supplies *semantic edits* as JSON (``osiris.engineering.proposal/v1``); deterministic
code alone performs schema validation, workspace confinement, pre-image verification, exact
anchor resolution, post-image construction, AST validation, patch generation, canonical artifact
digest and policy evaluation. Raw model output, validated IR, compiled patch and applied
artifact stay separately attributable. The same valid IR plus the same pre-image always
compiles to byte-identical output.

No fuzzy matching: an anchor that occurs zero or more than once is rejected, never guessed.
"""

from __future__ import annotations

import ast
import difflib
import hashlib
import json
import pathlib
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

PROPOSAL_SCHEMA = "osiris.engineering.proposal/v1"
COMPILED_SCHEMA = "osiris.engineering.compiled/v1"
ALLOWED_OPERATIONS = ("replace_exact",)
ALLOWED_PROFILES = ("pytest-targeted",)
PROHIBITED_SIDE_EFFECTS = ("network", "subprocess", "git", "credential_access", "model_acquisition")

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_EDIT_KEYS = {"operation", "path", "preimage_sha256", "anchor", "replacement"}
_TOP_KEYS = {"schema", "objective", "workspace", "edits", "verification"}
_FORBIDDEN_PARTS = {".git", "__pycache__"}


class ProposalError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class _DuplicateJSONKey(ValueError):
    def __init__(self, key: str):
        super().__init__(f"duplicate JSON key {key!r}")
        self.key = key


def _pairs_no_duplicates(pairs):
    obj: Dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise _DuplicateJSONKey(key)
        obj[key] = value
    return obj


def _canon(value: Any) -> str:
    from .exec_kernel import canon

    return canon(value)


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canon_sha(value: Any) -> str:
    return _sha256_hex(_canon(value).encode("utf-8"))


def parse_proposal(text: str) -> Dict[str, Any]:
    """Schema-validate raw model output into the proposal IR. Raises ProposalError."""
    if not isinstance(text, str) or not text.strip():
        raise ProposalError("EMPTY_PROPOSAL", "the model returned no proposal")
    candidate = text.strip()
    if candidate.startswith("```"):
        blocks = re.findall(r"```(?:json)?\s*(.*?)```", candidate, flags=re.DOTALL)
        if len(blocks) == 1:
            candidate = blocks[0].strip()
    try:
        ir = json.loads(candidate, object_pairs_hook=_pairs_no_duplicates)
    except _DuplicateJSONKey as exc:
        raise ProposalError("DUPLICATE_FIELD", f"proposal repeats JSON key {exc.key!r}") from None
    except ValueError:
        raise ProposalError("BAD_JSON", "the proposal is not valid JSON") from None
    if not isinstance(ir, dict):
        raise ProposalError("BAD_SCHEMA", "a proposal must be a JSON object")
    unknown = sorted(set(ir) - _TOP_KEYS)
    if unknown:
        raise ProposalError("UNKNOWN_FIELD", f"unexpected proposal field(s): {unknown}")
    if ir.get("schema") != PROPOSAL_SCHEMA:
        raise ProposalError("BAD_SCHEMA", f"expected {PROPOSAL_SCHEMA}")
    objective = ir.get("objective")
    if not isinstance(objective, str) or not objective.strip():
        raise ProposalError("BAD_OBJECTIVE", "objective must be a non-empty string")
    workspace = ir.get("workspace")
    if not isinstance(workspace, str) or not workspace.startswith("/"):
        raise ProposalError("BAD_WORKSPACE", "workspace must be an absolute path")
    edits = ir.get("edits")
    if not isinstance(edits, list) or not edits:
        raise ProposalError("BAD_EDITS", "edits must be a non-empty list")
    for index, edit in enumerate(edits):
        if not isinstance(edit, dict):
            raise ProposalError("BAD_EDIT", f"edits[{index}] must be an object")
        unknown_edit = sorted(set(edit) - _EDIT_KEYS)
        if unknown_edit:
            raise ProposalError("UNKNOWN_FIELD", f"edits[{index}] has unexpected field(s): {unknown_edit}")
        if edit.get("operation") not in ALLOWED_OPERATIONS:
            raise ProposalError("UNKNOWN_OPERATION", f"edits[{index}].operation must be one of {ALLOWED_OPERATIONS}")
        path = edit.get("path")
        if (not isinstance(path, str) or not path or path.startswith("/")
                or ".." in path.split("/") or "\\" in path):
            raise ProposalError("BAD_PATH", f"edits[{index}].path must be a relative confined path")
        if not isinstance(edit.get("preimage_sha256"), str) or not _SHA256_RE.fullmatch(edit["preimage_sha256"]):
            raise ProposalError("BAD_DIGEST", f"edits[{index}].preimage_sha256 must be 64 lowercase hex")
        if not isinstance(edit.get("anchor"), str) or not edit["anchor"]:
            raise ProposalError("BAD_ANCHOR", f"edits[{index}].anchor must be a non-empty string")
        if not isinstance(edit.get("replacement"), str):
            raise ProposalError("BAD_REPLACEMENT", f"edits[{index}].replacement must be a string")
    verification = ir.get("verification")
    if not isinstance(verification, dict) or set(verification) != {"profile"}:
        raise ProposalError("BAD_VERIFICATION", "verification must be an object with exactly a profile")
    if verification["profile"] not in ALLOWED_PROFILES:
        raise ProposalError("UNKNOWN_PROFILE", f"verification.profile must be one of {ALLOWED_PROFILES}")
    return ir


def _confined_target(workspace: pathlib.Path, relative: str) -> pathlib.Path:
    ws = workspace.resolve()
    parts = pathlib.PurePosixPath(relative).parts
    # Reject absolute/traversal paths before any filesystem probe: on Android
    # system dirs like /etc are symlinks, which would otherwise misclassify.
    if relative.startswith("/") or "\\" in relative or ".." in parts:
        raise ProposalError("BAD_PATH", f"{relative} must be a relative confined path")
    lexical = ws / relative
    for index, part in enumerate(parts):
        if part in _FORBIDDEN_PARTS or part.startswith(".env"):
            raise ProposalError("FORBIDDEN_PATH", f"{relative} is not an editable source path")
        if index < len(parts) - 1 and (ws.joinpath(*parts[:index + 1])).is_symlink():
            raise ProposalError("SYMLINK_ESCAPE", f"{relative} passes through a symlink")
    if lexical.is_symlink():
        raise ProposalError("SYMLINK_ESCAPE", f"{relative} is a symlink")
    resolved = lexical.resolve()
    if resolved != ws and ws not in resolved.parents:
        raise ProposalError("PATH_ESCAPE", f"{relative} resolves outside the workspace")
    if resolved.suffix != ".py" or not resolved.is_file():
        raise ProposalError("BAD_TARGET", f"{relative} must be an existing Python file")
    return resolved


@dataclass(frozen=True)
class CompiledEdit:
    path: str
    preimage_sha256: str
    post_image_sha256: str
    patch_sha256: str
    anchor_occurrences: int


@dataclass(frozen=True)
class CompiledProposal:
    ir: Dict[str, Any]
    ir_sha256: str
    workspace: str
    edits: Tuple[CompiledEdit, ...]
    patches: Dict[str, str] = field(default_factory=dict)
    post_images: Dict[str, str] = field(default_factory=dict)
    artifact: Dict[str, Any] = field(default_factory=dict)
    artifact_sha256: str = ""
    policy: Dict[str, Any] = field(default_factory=dict)

    def target_paths(self, workspace: pathlib.Path) -> List[pathlib.Path]:
        return [pathlib.Path(self.workspace) / edit.path for edit in self.edits]


def compile_proposal(ir: Dict[str, Any], workspace: str) -> CompiledProposal:
    """Deterministically compile a validated IR against a workspace.

    Pipeline: workspace validation -> per-edit confinement -> pre-image verification ->
    exact anchor resolution -> post-image -> AST validation -> patch generation ->
    canonical artifact digest -> policy evaluation.
    """
    ws = pathlib.Path(workspace).expanduser().resolve()
    if not ws.is_dir():
        raise ProposalError("BAD_WORKSPACE", f"{workspace} is not a directory")
    ir_sha256 = _canon_sha(ir)
    compiled_edits: List[CompiledEdit] = []
    patches: Dict[str, str] = {}
    post_images: Dict[str, str] = {}
    for edit in ir["edits"]:
        relative = edit["path"]
        target = _confined_target(ws, relative)
        pre_bytes = target.read_bytes()
        pre_sha = _sha256_hex(pre_bytes)
        if pre_sha != edit["preimage_sha256"]:
            raise ProposalError("STALE_PREIMAGE",
                                f"{relative} changed on disk (expected {edit['preimage_sha256']}, found {pre_sha})")
        content = pre_bytes.decode("utf-8")
        anchor = edit["anchor"]
        occurrences = content.count(anchor)
        if occurrences != 1:
            raise ProposalError("ANCHOR_AMBIGUOUS",
                                f"anchor matched {occurrences} times in {relative}; it must match exactly once")
        post = content.replace(anchor, edit["replacement"])
        if post == content:
            raise ProposalError("EMPTY_EDIT", f"the edit would not change {relative}")
        try:
            ast.parse(post)
        except SyntaxError as exc:
            raise ProposalError("BAD_AST", f"post-image of {relative} does not parse: {exc}") from None
        patch = "".join(difflib.unified_diff(
            content.splitlines(keepends=True), post.splitlines(keepends=True),
            fromfile=f"a/{relative}", tofile=f"b/{relative}"))
        patches[relative] = patch
        post_images[relative] = post
        compiled_edits.append(CompiledEdit(
            path=relative, preimage_sha256=pre_sha,
            post_image_sha256=_sha256_hex(post.encode("utf-8")),
            patch_sha256=_sha256_hex(patch.encode("utf-8")),
            anchor_occurrences=occurrences))
    artifact = {
        "schema": COMPILED_SCHEMA,
        "proposal_sha256": ir_sha256,
        "objective": ir["objective"],
        "workspace": str(ws),
        "verification_profile": ir["verification"]["profile"],
        "edits": [e.__dict__ for e in compiled_edits],
    }
    policy = {
        "workspace": str(ws),
        "file_scope": [edit.path for edit in compiled_edits],
        "operations": sorted({ir_edits["operation"] for ir_edits in ir["edits"]}),
        "verification_profile": ir["verification"]["profile"],
        "prohibited_side_effects": list(PROHIBITED_SIDE_EFFECTS),
    }
    artifact_sha256 = _canon_sha(artifact)
    artifact["artifact_sha256"] = artifact_sha256
    return CompiledProposal(ir=ir, ir_sha256=ir_sha256, workspace=str(ws),
                            edits=tuple(compiled_edits), patches=patches,
                            post_images=post_images, artifact=artifact,
                            artifact_sha256=artifact_sha256, policy=policy)


def apply_compiled(compiled: CompiledProposal) -> Dict[str, Any]:
    """Write each post-image atomically. Only files named in the compiled artifact change."""
    result: Dict[str, Any] = {"files": {}}
    for edit in compiled.edits:
        target = pathlib.Path(compiled.workspace) / edit.path
        post = compiled.post_images[edit.path]
        temporary = target.with_suffix(".py.tmp")
        temporary.write_text(post, encoding="utf-8")
        temporary.replace(target)
        result["files"][edit.path] = {
            "preimage_sha256": edit.preimage_sha256,
            "post_image_sha256": _sha256_hex(target.read_bytes()),
        }
    return result


def grant_for(authorize: str, compiled: CompiledProposal, *, max_attempts: int,
              retry_of: Optional[str] = None) -> Dict[str, Any]:
    """ACT-16: one bounded authorization per compiled artifact, never inherited across revisions."""
    return {
        "schema": "osiris.engineering.grant/v1",
        "authorize": authorize,
        "artifact_sha256": compiled.artifact_sha256,
        "proposal_sha256": compiled.ir_sha256,
        "workspace": compiled.workspace,
        "file_scope": [edit.path for edit in compiled.edits],
        "operations": sorted({edit["operation"] for edit in compiled.ir["edits"]}),
        "max_attempts": max_attempts,
        "retry_of": retry_of or "",
        "verification_profile": compiled.ir["verification"]["profile"],
        "prohibited_side_effects": list(PROHIBITED_SIDE_EFFECTS),
    }


def grant_digest(grant: Dict[str, Any]) -> str:
    return _canon_sha(grant)
