#!/bin/bash
set -e
cd /home/osiris/src/quantum-osiris/osiris-cli
export PYTHONPATH=$PWD
PY=$HOME/.venvs/osiris/bin/python
mkdir -p artifacts/memory/restored
if [ ! -f artifacts/memory/backup-passphrase ]; then
  $PY -c "import secrets,pathlib; pathlib.Path('artifacts/memory/backup-passphrase').write_text(secrets.token_hex(32)+'\n')"
  chmod 600 artifacts/memory/backup-passphrase
fi
$PY -m osiris_cli.memory_sync backup --root "$HOME/.osiris" \
  --file living/exchanges.jsonl --file tasks/task_runs.jsonl \
  --out artifacts/memory/beta-memory.osiris --passphrase-file artifacts/memory/backup-passphrase
rm -rf artifacts/memory/restored
$PY -m osiris_cli.memory_sync restore --archive artifacts/memory/beta-memory.osiris \
  --out-dir artifacts/memory/restored --passphrase-file artifacts/memory/backup-passphrase > artifacts/memory/restore-result.json
$PY - <<'PY'
import hashlib, json, pathlib
src = pathlib.Path.home() / ".osiris"
dst = pathlib.Path("artifacts/memory/restored")
rows = []
for rel in ("living/exchanges.jsonl", "tasks/task_runs.jsonl"):
    a = hashlib.sha256((src / rel).read_bytes()).hexdigest()
    b = hashlib.sha256((dst / rel).read_bytes()).hexdigest()
    rows.append({"path": rel, "source_sha256": a, "restored_sha256": b, "equal": a == b})
print(json.dumps({"backup_bytes": pathlib.Path("artifacts/memory/beta-memory.osiris").stat().st_size,
                  "backup_sha256": hashlib.sha256(pathlib.Path("artifacts/memory/beta-memory.osiris").read_bytes()).hexdigest(),
                  "files": rows, "all_equal": all(r["equal"] for r in rows)}, indent=2, sort_keys=True))
PY
