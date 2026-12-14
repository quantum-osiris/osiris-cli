import hashlib
import pathlib
import sys

WORKSPACE = pathlib.Path("/home/osiris/src/quantum-osiris/engineering-workspaces/phase03-task-protocol")
DIFF = pathlib.Path("/home/osiris/src/quantum-osiris/osiris-cli/artifacts/engineering/phase03-task-protocol/proposal-final.diff")
ALLOWED = {"osiris_cli/orchestration/task_protocol.py"}

lines = DIFF.read_text(encoding="utf-8").splitlines()
old_lines: list[str] = []
new_lines: list[str] = []
paths: dict[str, str] = {}
index = 0
while index < len(lines):
    line = lines[index]
    if line.startswith("--- "):
        paths["old"] = line[4:].strip().removeprefix("a/")
    elif line.startswith("+++ "):
        paths["new"] = line[4:].strip().removeprefix("b/")
    elif line.startswith("@@"):
        index += 1
        while index < len(lines) and not lines[index].startswith("@@"):
            entry = lines[index]
            if entry.startswith(" ") or entry == "":
                old_lines.append(entry[1:] if entry else "")
                new_lines.append(entry[1:] if entry else "")
            elif entry.startswith("-"):
                old_lines.append(entry[1:])
            elif entry.startswith("+"):
                new_lines.append(entry[1:])
            index += 1
        continue
    index += 1

if paths.get("old") != paths.get("new") or paths.get("old") not in ALLOWED:
    raise SystemExit(f"path not allowlisted: {paths}")
target = WORKSPACE / paths["old"]
before = target.read_text(encoding="utf-8")
before_sha = hashlib.sha256(before.encode()).hexdigest()
target_lines = before.splitlines()
indices = [i for i in range(len(target_lines) - len(old_lines) + 1)
           if target_lines[i:i + len(old_lines)] == old_lines]
if len(indices) != 1:
    raise SystemExit(f"context must match exactly once, found {len(indices)}")
start = indices[0]
after_lines = target_lines[:start] + new_lines + target_lines[start + len(old_lines):]
after = "\n".join(after_lines) + "\n"
if after == before:
    raise SystemExit("patch produced no change")
temporary = target.with_suffix(".py.tmp")
temporary.write_text(after, encoding="utf-8")
temporary.replace(target)
after_sha = hashlib.sha256(target.read_bytes()).hexdigest()
print(f"applied={paths['old']} old_sha256={before_sha} new_sha256={after_sha} added={len(new_lines) - len(old_lines)}")
