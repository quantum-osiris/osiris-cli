"""Make an upstream SKILL.md bundle loadable under the universal two-key schema (P0-06).

Upstream skills (Claude Code, Vibe, Copilot, third parties) often carry frontmatter keys beyond
``name`` and ``description`` -- ``allowed-tools``, ``disable-model-invocation``, ``license``,
nested ``metadata`` -- or a folded multi-line description. skills_runtime.validate_skill_file
rejects those as NON_UNIVERSAL_KEYS / MALFORMED_YAML_LINE, and strict parsers in sibling CLIs
reject them outright.

``normalize()`` writes a *new* skill directory and changes nothing upstream:

- Deterministic: the same upstream bytes give the same output bytes (no clock, no randomness).
- Non-executing: frontmatter is read with ``yaml.safe_load``; no file in the bundle is run,
  imported or made executable. Companion files are copied byte for byte.
- Upstream preserved: the original SKILL.md is kept at ``.upstream/SKILL.md``; every upstream file's
  SHA-256 and every output file's SHA-256 go into ``.osiris-skill-normalization.json``.
- Nothing dropped silently: every non-universal key is moved, with its value, into a section of
  the body and into the manifest. A file that is not copied (a symlink, a credential-pattern
  path) is listed with its reason.
- Gates not weakened: a key that restricts or grants execution (``allowed-tools``,
  ``disable-model-invocation``, ``hooks``, ...) stops being enforced by any host once it leaves
  the frontmatter. So by default such a skill is refused. ``carry_security_metadata=True`` is
  the operator's explicit choice to proceed anyway. The manifest then records
  ``security_metadata_enforced: false`` and the body states it. Keys the normalizer does not
  know are treated as security-relevant.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from osiris_cli.probes import is_forbidden_secret_parts

NORMALIZER_VERSION = 1
MANIFEST_NAME = ".osiris-skill-normalization.json"
UPSTREAM_COPY = ".upstream/SKILL.md"
UNIVERSAL_KEYS = ("name", "description")
#: Keys that change what a skill may run, when it runs, or with which tools. Moving them out of
#: the frontmatter means no host enforces them.
SECURITY_KEYS = frozenset({
    "allowed-tools", "allowed_tools", "disallowed-tools", "disallowed_tools", "tools", "permissions",
    "disable-model-invocation", "user-invocable", "hooks", "context", "agent", "env", "sandbox",
    "network", "mode", "requires", "model",
})
#: Keys known to be descriptive only.
DESCRIPTIVE_KEYS = frozenset({
    "license", "version", "metadata", "author", "authors", "tags", "keywords", "homepage",
    "repository", "category", "compatibility", "argument-hint", "when_to_use", "when-to-use",
})
SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_FRONTMATTER_RE = re.compile(r"^---[ \t]*\n(.*?)\n---[ \t]*\n?(.*)$", re.DOTALL)
DESCRIPTION_MAX = 1024


class NormalizeRefused(RuntimeError):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _slug(raw: str) -> str:
    return re.sub(r"-{2,}", "-", re.sub(r"[^a-z0-9]+", "-", raw.lower())).strip("-")[:64].strip("-")


def _yaml_scalar(value: str) -> str:
    """A one-line YAML scalar; quoted (JSON double quotes are valid YAML) only when plain would misparse."""
    plain_ok = (value and value == value.strip() and ": " not in value and " #" not in value
                and not value.endswith(":") and value[0] not in "!&*{}[]|>'\"%@`#,?-:")
    return value if plain_ok else json.dumps(value, ensure_ascii=False)


def _render(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def parse_skill_md(text: str) -> Tuple[Dict[str, Any], str]:
    text = text.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")
    m = _FRONTMATTER_RE.match(text)
    if not m:
        raise NormalizeRefused("NO_FRONTMATTER", "SKILL.md does not start with a --- frontmatter --- block")
    try:
        meta = yaml.safe_load(m.group(1))
    except yaml.YAMLError as exc:
        raise NormalizeRefused("UNPARSEABLE_FRONTMATTER", str(exc).splitlines()[0]) from None
    if not isinstance(meta, dict):
        raise NormalizeRefused("UNPARSEABLE_FRONTMATTER", "frontmatter is not a key: value mapping")
    return {str(k): v for k, v in meta.items()}, m.group(2)


def _walk(upstream: Path) -> Tuple[List[Tuple[str, Path]], List[Dict[str, str]]]:
    files, skipped = [], []
    for dirpath, dirnames, filenames in os.walk(upstream, followlinks=False):
        dirnames.sort()
        rel_dir = Path(dirpath).relative_to(upstream)
        for d in list(dirnames):
            p = Path(dirpath) / d
            if p.is_symlink():
                skipped.append({"path": (rel_dir / d).as_posix(), "reason": "symlink (not followed)"})
                dirnames.remove(d)
            elif d in (".git", ".upstream"):
                skipped.append({"path": (rel_dir / d).as_posix(), "reason": "repository/normalizer metadata"})
                dirnames.remove(d)
        for f in sorted(filenames):
            rel = (rel_dir / f).as_posix()
            p = Path(dirpath) / f
            if p.is_symlink():
                skipped.append({"path": rel, "reason": "symlink (not followed)"})
            elif is_forbidden_secret_parts(Path(rel).parts):
                skipped.append({"path": rel, "reason": "credential-pattern path (never read or copied)"})
            elif rel == MANIFEST_NAME:
                skipped.append({"path": rel, "reason": "an earlier normalization manifest"})
            elif p.is_file():
                files.append((rel, p))
    return files, skipped


def normalize(upstream_dir: str | os.PathLike, out_root: str | os.PathLike, *,
              carry_security_metadata: bool = False, dry_run: bool = False) -> Dict[str, Any]:
    """Write ``<out_root>/<name>/`` from the skill at ``upstream_dir``; return the manifest."""
    upstream = Path(upstream_dir).resolve()
    skill_md = upstream / "SKILL.md"
    if skill_md.is_symlink() or not skill_md.is_file():
        raise NormalizeRefused("NO_SKILL_MD", f"{upstream} has no regular SKILL.md")
    raw = skill_md.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise NormalizeRefused("INVALID_UTF8", str(exc)) from None
    meta, body = parse_skill_md(text)

    upstream_name = meta.get("name")
    name = str(upstream_name) if isinstance(upstream_name, str) and upstream_name else upstream.name
    renamed_from = None
    if not SKILL_NAME_RE.match(name) or len(name) > 64:
        renamed_from, name = name, _slug(name)
        if not name:
            raise NormalizeRefused("INVALID_NAME", f"{renamed_from!r} has no usable lowercase a-z0-9 name")

    desc_raw = meta.get("description")
    if not isinstance(desc_raw, str) or not desc_raw.strip():
        raise NormalizeRefused("NO_DESCRIPTION", "the upstream skill has no description; none is invented")
    description = " ".join(desc_raw.split())
    full_description = None
    if len(description) > DESCRIPTION_MAX:
        full_description = description
        cut = description[:DESCRIPTION_MAX - 40].rsplit(" ", 1)[0]
        description = cut + " ... (full text in the body)"

    extra = {k: meta[k] for k in sorted(meta) if k not in UNIVERSAL_KEYS}
    security = {k: v for k, v in extra.items() if k in SECURITY_KEYS or k not in DESCRIPTIVE_KEYS}
    descriptive = {k: v for k, v in extra.items() if k not in security}
    if security and not carry_security_metadata:
        raise NormalizeRefused(
            "SECURITY_METADATA_WOULD_BE_UNENFORCED",
            f"{', '.join(security)} restrict(s) or grant(s) execution; outside the frontmatter no host enforces "
            "them. Pass carry_security_metadata (--carry-security-metadata) to proceed knowingly.")

    out_dir = Path(out_root).resolve() / name
    if out_dir == upstream or upstream in out_dir.parents or out_dir in upstream.parents:
        raise NormalizeRefused("TARGET_OVERLAPS_UPSTREAM", f"{out_dir} overlaps the upstream skill {upstream}")
    if out_dir.exists() or out_dir.is_symlink():
        raise NormalizeRefused("TARGET_EXISTS", f"{out_dir} exists; nothing is overwritten")

    new_body = body.rstrip("\n") + "\n"
    if extra or full_description:
        sec = ["", "## Upstream frontmatter (moved here by the OSIRIS skill normalizer)", ""]
        if security:
            sec += ["### Execution constraints -- NOT enforced by this file", "",
                    "The upstream skill declared these in its frontmatter, where a host enforces them. Here "
                    "they are text: whoever runs this skill must apply them.", ""]
            sec += [f"- `{k}`: {_render(v)}" for k, v in security.items()] + [""]
        if descriptive:
            sec += ["### Other metadata", ""] + [f"- `{k}`: {_render(v)}" for k, v in descriptive.items()] + [""]
        if full_description:
            sec += ["### Full upstream description", "", full_description, ""]
        new_body += "\n".join(sec)
    out_md = f"---\nname: {name}\ndescription: {_yaml_scalar(description)}\n---\n{new_body}".encode("utf-8")

    files, skipped = _walk(upstream)
    manifest: Dict[str, Any] = {
        "schema": "osiris.skill-normalization.v1",
        "normalizer_version": NORMALIZER_VERSION,
        "executed": False,
        "upstream": {"dir": str(upstream), "skill_md_sha256": _sha(raw),
                     "files": {rel: _sha(p.read_bytes()) for rel, p in files}},
        "name": name,
        "renamed_from": renamed_from,
        "description_shortened": full_description is not None,
        "moved_keys": {k: _render(v) for k, v in extra.items()},
        "security_metadata": {k: _render(v) for k, v in security.items()},
        "security_metadata_enforced": not security,
        "skipped": skipped,
    }
    out_files = {rel: digest for rel, digest in manifest["upstream"]["files"].items() if rel != "SKILL.md"}
    out_files["SKILL.md"] = _sha(out_md)
    out_files[UPSTREAM_COPY] = _sha(raw)
    manifest["output"] = {"dir": str(out_dir), "files": dict(sorted(out_files.items()))}
    if dry_run:
        return manifest

    out_dir.mkdir(parents=True, exist_ok=False)
    for rel, src in files:
        if rel == "SKILL.md":
            continue
        dst = out_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)          # bytes only: no mode bits, so nothing becomes executable
        os.chmod(dst, 0o644)
    (out_dir / "SKILL.md").write_bytes(out_md)
    (out_dir / UPSTREAM_COPY).parent.mkdir(parents=True, exist_ok=True)
    (out_dir / UPSTREAM_COPY).write_bytes(raw)
    (out_dir / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    for rel, digest in out_files.items():
        if _sha((out_dir / rel).read_bytes()) != digest:
            raise NormalizeRefused("COPY_MISMATCH", f"{rel} does not match its recorded hash after writing")
    return manifest


def main(argv: Optional[List[str]] = None) -> int:
    import argparse

    from osiris_cli.skills_runtime import validate_skill_file

    ap = argparse.ArgumentParser(prog="python -m osiris_cli.skill_normalizer",
                                 description="Write a universal-schema copy of an upstream skill. "
                                             "Nothing upstream changes and nothing is run.")
    ap.add_argument("upstream_dir")
    ap.add_argument("out_root")
    ap.add_argument("--carry-security-metadata", action="store_true",
                    help="proceed when execution-restricting keys would stop being enforced")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    try:
        m = normalize(a.upstream_dir, a.out_root, carry_security_metadata=a.carry_security_metadata,
                      dry_run=a.dry_run)
    except NormalizeRefused as exc:
        print(f"refused: {exc.code}: {exc.detail}")
        return 2
    print(f"{'would write' if a.dry_run else 'wrote'} {m['output']['dir']}")
    for k, v in m["moved_keys"].items():
        print(f"  moved {k}{' (security; NOT enforced)' if k in m['security_metadata'] else ''}: {v}")
    for s in m["skipped"]:
        print(f"  not copied: {s['path']} -- {s['reason']}")
    if not a.dry_run:
        rec = validate_skill_file(Path(m["output"]["dir"]) / "SKILL.md", require_trigger_phrase=False)
        print(f"  validation: {'valid' if rec.valid else 'INVALID'}"
              + "".join(f"\n    {i.code}: {i.message}" for i in rec.issues))
        return 0 if rec.valid else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
