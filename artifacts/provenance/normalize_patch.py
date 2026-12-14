import pathlib
import re

src = pathlib.Path("/home/osiris/src/quantum-osiris/osiris-cli/artifacts/engineering/phase03-task-protocol/proposal-attempt-3.diff")
out = src.with_name("proposal-normalized.diff")
lines = src.read_text(encoding="utf-8").splitlines()
result = []
index = 0
while index < len(lines):
    line = lines[index]
    match = re.match(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@(.*)$", line)
    if not match:
        result.append(line)
        index += 1
        continue
    old_start, new_start, tail = int(match.group(1)), int(match.group(2)), match.group(3)
    index += 1
    body = []
    old_count = new_count = 0
    while index < len(lines) and not lines[index].startswith("@@"):
        body.append(lines[index])
        if lines[index].startswith(" ") or lines[index] == "":
            old_count += 1
            new_count += 1
        elif lines[index].startswith("-"):
            old_count += 1
        elif lines[index].startswith("+"):
            new_count += 1
        index += 1
    result.append(f"@@ -{old_start},{old_count} +{new_start},{new_count} @@{tail}")
    result.extend(body)
out.write_text("\n".join(result) + "\n", encoding="utf-8")
print(out)
print("\n".join(result))
