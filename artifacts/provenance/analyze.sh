#!/bin/bash
set -e
cd /home/osiris/src/quantum-osiris/osiris-cli

echo "PWD=$(pwd)"
echo "BETA_HEAD=$(git rev-parse HEAD)"
echo "ACP_AT_BETA_HEAD=$(git ls-tree -r --name-only HEAD | grep -c 'osiris_cli/acp/terminal' || true)"
echo "ACP_AT_31e8c1cf=$(git ls-tree -r --name-only 31e8c1cf | grep -c 'osiris_cli/acp/terminal' || true)"
echo "ACP_AT_5a5a077=$(git ls-tree -r --name-only 5a5a077 | grep -c 'osiris_cli/acp/terminal' || true)"

echo "== Alpha shared-file origin =="
~/.venvs/osiris/bin/python - <<'PY'
import hashlib
import json
import subprocess
from pathlib import Path

alpha = json.load(open("artifacts/provenance/alpha.json"))
by_path = {row["path"]: row["sha256"] for row in alpha["runtime_source"]["files"]}
for commit in ("31e8c1cf", "5a5a077", "HEAD"):
    matches = 0
    checked = 0
    missing = 0
    for path, digest in by_path.items():
        proc = subprocess.run(["git", "show", f"{commit}:{path}"], capture_output=True)
        if proc.returncode != 0:
            missing += 1
            continue
        checked += 1
        if hashlib.sha256(proc.stdout).hexdigest() == digest:
            matches += 1
    print(f"{commit}: alpha_files={len(by_path)} checked={checked} matched={matches} absent={missing}")

# Which beta files exist identically in alpha's HEAD checkout?
beta = json.load(open("artifacts/provenance/beta.json"))
beta_by_path = {row["path"]: row["sha256"] for row in beta["runtime_source"]["files"]}
for path, digest in sorted(beta_by_path.items()):
    proc = subprocess.run(["git", "show", f"5a5a077:{path}"], capture_output=True)
    in_5a5 = proc.returncode == 0
    same_5a5 = in_5a5 and hashlib.sha256(proc.stdout).hexdigest() == digest
    if not same_5a5:
        print("BETA_FILE_NOT_IN_ALPHA_HEAD", path, "in_5a5=", in_5a5, "same=", same_5a5)
PY

echo "== Recovery bundle secret-path audit =="
for f in artifacts/provenance/beta-recovery.tgz artifacts/provenance/alpha-recovery.tgz; do
  echo "BUNDLE=$f"
  echo "ENTRIES=$(tar -tzf "$f" | wc -l)"
  tar -tzf "$f" | grep -E '(^|/)(\.env|id_rsa|id_ed25519|\.netrc|apikey)|\.(pem|key)$' || echo "NO_SECRET_PATHS"
done
