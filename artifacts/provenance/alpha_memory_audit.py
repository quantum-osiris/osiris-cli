import hashlib
import json
import pathlib

from osiris_cli.memory_sync import audit_archive

base = pathlib.Path("/sdcard/osiris-memory")
for archive in sorted(base.glob("*.tgz")):
    print(json.dumps(audit_archive(archive), sort_keys=True))
ledger = base / "alpha-receipts-20261214.jsonl"
raw = ledger.read_bytes()
keys = set()
lines = 0
for line in raw.splitlines():
    if line.strip():
        lines += 1
        row = json.loads(line)
        if isinstance(row, dict):
            keys.update(row.keys())
print(json.dumps({"ledger": str(ledger), "sha256": hashlib.sha256(raw).hexdigest(),
                  "lines": lines, "row_keys": sorted(keys)}, sort_keys=True))
