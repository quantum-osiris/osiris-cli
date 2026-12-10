"""P0-06: upstream skills become loadable under the two-key schema without changing upstream,
running anything, dropping metadata silently, or quietly un-enforcing an execution gate."""
from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path

import pytest

from osiris_cli import skill_normalizer as sn
from osiris_cli.skills_runtime import validate_skill_file

CLAUDE_STYLE = """---
name: pdf-tools
description: >
  Extract text and tables from PDF files.
  Use when the user hands over a PDF.
allowed-tools: Read, Bash(python3 scripts/extract.py:*)
disable-model-invocation: true
license: MIT
metadata:
  author: someone
  version: 2
---
# PDF tools

Run `scripts/extract.py` on the file.
"""


def _skill(root: Path, name: str, text: str, extra=None) -> Path:
    d = root / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(text, encoding="utf-8")
    for rel, data in (extra or {}).items():
        (d / rel).parent.mkdir(parents=True, exist_ok=True)
        (d / rel).write_text(data, encoding="utf-8")
    return d


def _tree(d: Path):
    return {p.relative_to(d).as_posix(): (hashlib.sha256(p.read_bytes()).hexdigest(), stat.S_IMODE(p.lstat().st_mode))
            for p in sorted(d.rglob("*")) if p.is_file() or p.is_symlink()}


@pytest.fixture
def upstream(tmp_path):
    d = _skill(tmp_path / "up", "pdf-tools", CLAUDE_STYLE, {
        "scripts/extract.py": "import pathlib; pathlib.Path('RAN').write_text('x')\n",
        "references/notes.md": "notes\n",
    })
    os.chmod(d / "scripts" / "extract.py", 0o755)
    return d


def test_security_metadata_is_never_dropped_quietly(upstream, tmp_path):
    with pytest.raises(sn.NormalizeRefused) as e:
        sn.normalize(upstream, tmp_path / "out")
    assert e.value.code == "SECURITY_METADATA_WOULD_BE_UNENFORCED"
    assert "allowed-tools" in e.value.detail and "disable-model-invocation" in e.value.detail
    assert not (tmp_path / "out").exists()


def test_carried_security_metadata_is_stated_in_body_and_manifest(upstream, tmp_path):
    before = _tree(upstream)
    m = sn.normalize(upstream, tmp_path / "out", carry_security_metadata=True)
    out = tmp_path / "out" / "pdf-tools"
    text = (out / "SKILL.md").read_text(encoding="utf-8")
    assert text.startswith("---\nname: pdf-tools\ndescription: Extract text and tables from PDF files. "
                           "Use when the user hands over a PDF.\n---\n# PDF tools\n")
    assert "NOT enforced by this file" in text
    assert "- `allowed-tools`: Read, Bash(python3 scripts/extract.py:*)" in text
    assert "- `disable-model-invocation`: true" in text and "- `license`: MIT" in text
    assert '- `metadata`: {"author": "someone", "version": 2}' in text
    assert m["security_metadata"] == {"allowed-tools": "Read, Bash(python3 scripts/extract.py:*)",
                                      "disable-model-invocation": "true"}
    assert m["security_metadata_enforced"] is False and m["executed"] is False
    assert json.loads((out / sn.MANIFEST_NAME).read_text()) == m
    assert validate_skill_file(out / "SKILL.md", require_trigger_phrase=True).valid
    # upstream untouched, original kept, companions byte for byte, nothing ran, nothing executable
    assert _tree(upstream) == before
    assert (out / ".upstream" / "SKILL.md").read_bytes() == (upstream / "SKILL.md").read_bytes()
    assert (out / "scripts/extract.py").read_bytes() == (upstream / "scripts/extract.py").read_bytes()
    assert stat.S_IMODE((out / "scripts/extract.py").stat().st_mode) & 0o111 == 0
    assert not (upstream / "RAN").exists() and not (out / "RAN").exists() and not Path("RAN").exists()
    for rel, digest in m["output"]["files"].items():
        assert hashlib.sha256((out / rel).read_bytes()).hexdigest() == digest
    assert m["upstream"]["files"]["scripts/extract.py"] == m["output"]["files"]["scripts/extract.py"]


def test_the_same_upstream_gives_the_same_bytes(upstream, tmp_path):
    sn.normalize(upstream, tmp_path / "a", carry_security_metadata=True)
    sn.normalize(upstream, tmp_path / "b", carry_security_metadata=True)
    a, b = tmp_path / "a" / "pdf-tools", tmp_path / "b" / "pdf-tools"
    for rel in ("SKILL.md", ".upstream/SKILL.md", "scripts/extract.py", "references/notes.md"):
        assert (a / rel).read_bytes() == (b / rel).read_bytes()
    ma, mb = (json.loads((x / sn.MANIFEST_NAME).read_text()) for x in (a, b))
    ma["output"].pop("dir"), mb["output"].pop("dir")
    assert ma == mb


def test_a_universal_skill_passes_through_unchanged(tmp_path):
    text = "---\nname: tidy\ndescription: Tidies imports. Use when imports are messy.\n---\n# Tidy\n\nSort them.\n"
    up = _skill(tmp_path / "up", "tidy", text)
    m = sn.normalize(up, tmp_path / "out")
    assert (tmp_path / "out" / "tidy" / "SKILL.md").read_text(encoding="utf-8") == text
    assert m["moved_keys"] == {} and m["security_metadata_enforced"] is True


def test_an_unknown_key_is_treated_as_security_relevant(tmp_path):
    up = _skill(tmp_path / "up", "x-skill", "---\nname: x-skill\ndescription: Does x things. Use when x.\n"
                                            "run-as: root\n---\nbody\n")
    with pytest.raises(sn.NormalizeRefused, match="run-as"):
        sn.normalize(up, tmp_path / "out")


def test_symlinks_and_credential_paths_are_listed_not_copied(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("x")
    up = _skill(tmp_path / "up", "s", "---\nname: s\ndescription: Something useful. Use when needed.\n---\nb\n",
                {"assets/.env": "TOKEN=1\n", "assets/ok.txt": "ok\n"})
    (up / "link").symlink_to(outside)
    m = sn.normalize(up, tmp_path / "out")
    skipped = {s["path"]: s["reason"] for s in m["skipped"]}
    assert "symlink" in skipped["link"] and "credential" in skipped["assets/.env"]
    out = tmp_path / "out" / "s"
    assert (out / "assets/ok.txt").exists() and not (out / "assets/.env").exists() and not (out / "link").exists()
    assert "assets/.env" not in m["upstream"]["files"]


def test_names_and_long_descriptions_are_fixed_in_the_open(tmp_path):
    long_desc = "Use when reviewing. " + "word " * 400
    up = _skill(tmp_path / "up", "My Skill", f"---\nname: My Skill\ndescription: {long_desc}\n---\nbody\n")
    m = sn.normalize(up, tmp_path / "out")
    out = tmp_path / "out" / "my-skill"
    assert m["renamed_from"] == "My Skill" and m["name"] == "my-skill" and m["description_shortened"] is True
    rec = validate_skill_file(out / "SKILL.md")
    assert rec.valid, rec.issues
    assert " ".join(long_desc.split()) in (out / "SKILL.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("text, code", [
    ("no frontmatter\n", "NO_FRONTMATTER"),
    ("---\nname: [unclosed\n---\nb\n", "UNPARSEABLE_FRONTMATTER"),
    ("---\nname: s\n---\nb\n", "NO_DESCRIPTION"),
])
def test_unusable_upstream_is_refused(tmp_path, text, code):
    up = _skill(tmp_path / "up", "s", text)
    with pytest.raises(sn.NormalizeRefused) as e:
        sn.normalize(up, tmp_path / "out")
    assert e.value.code == code


def test_nothing_is_overwritten_and_upstream_is_never_the_target(upstream, tmp_path):
    (tmp_path / "out" / "pdf-tools").mkdir(parents=True)
    with pytest.raises(sn.NormalizeRefused, match="TARGET_EXISTS"):
        sn.normalize(upstream, tmp_path / "out", carry_security_metadata=True)
    with pytest.raises(sn.NormalizeRefused, match="TARGET_OVERLAPS_UPSTREAM"):
        sn.normalize(upstream, upstream.parent, carry_security_metadata=True)


def test_dry_run_writes_nothing(upstream, tmp_path):
    m = sn.normalize(upstream, tmp_path / "out", carry_security_metadata=True, dry_run=True)
    assert m["name"] == "pdf-tools" and not (tmp_path / "out").exists()


def test_cli(upstream, tmp_path, capsys):
    assert sn.main([str(upstream), str(tmp_path / "out")]) == 2
    assert "refused: SECURITY_METADATA_WOULD_BE_UNENFORCED" in capsys.readouterr().out
    assert sn.main([str(upstream), str(tmp_path / "out"), "--carry-security-metadata"]) == 0
    out = capsys.readouterr().out
    assert "moved allowed-tools (security; NOT enforced)" in out and "validation: valid" in out
