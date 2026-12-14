#!/bin/bash
set -e
cd /home/osiris/src/quantum-osiris/osiris-cli
export PYTHONPATH=$PWD
PY=$HOME/.venvs/osiris/bin/python
mkdir -p artifacts/qualification
LLAMA=$(PYTHONPATH=$PWD $PY -c "import json; print([m['digest'] for m in json.load(open('artifacts/capabilities/beta-models.json')) if m['model']=='llama3.2:3b'][0])")
QWEN=$(PYTHONPATH=$PWD $PY -c "import json; print([m['digest'] for m in json.load(open('artifacts/capabilities/beta-models.json')) if m['model']=='qwen2.5-coder:7b'][0])")
echo "llama_digest=$LLAMA qwen_digest=$QWEN"
$PY -m osiris_cli.orchestration.role_qualification --model llama3.2:3b --node node-beta \
  --digest "$LLAMA" --timeout 240 --out artifacts/qualification/beta-llama3.2-3b.json > /tmp/qual-llama.log 2>&1 || true
$PY -m osiris_cli.orchestration.role_qualification --model qwen2.5-coder:7b --node node-beta \
  --digest "$QWEN" --timeout 240 --out artifacts/qualification/beta-qwen2.5-coder-7b.json > /tmp/qual-qwen.log 2>&1 || true
$PY - <<'PY'
import json, pathlib
for path in sorted(pathlib.Path("artifacts/qualification").glob("beta-*.json")):
    d = json.loads(path.read_text())
    print(path.name, "qualified", d["qualified"], "passed", d["passed_roles"], "total_ms", d["total_latency_ms"])
    for r in d["roles"]:
        print(" ", r["role"], r["passed"], r.get("latency_ms"), r.get("tokens_per_s"), str(r.get("detail"))[:90])
PY
