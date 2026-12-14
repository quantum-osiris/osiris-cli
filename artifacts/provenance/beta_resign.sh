#!/bin/bash
set -e
cd /home/osiris/src/quantum-osiris/osiris-cli
export PYTHONPATH=$PWD
PY=$HOME/.venvs/osiris/bin/python

$PY - <<'PY'
import json
models = json.load(open("artifacts/capabilities/beta-models.json"))
quals = {
    "llama3.2:3b": json.load(open("artifacts/qualification/beta-llama3.2-3b.json")),
    "qwen2.5-coder:7b": json.load(open("artifacts/qualification/beta-qwen2.5-coder-7b.json")),
}
for row in models:
    qual = quals.get(row["model"])
    if qual:
        row["capabilities"] = list(qual["passed_roles"])
        row["qualified"] = bool(qual["qualified"])
        row["qualification_evidence_sha256"] = qual["evidence_sha256"]
open("artifacts/capabilities/beta-models.json", "w").write(json.dumps(models, indent=2) + "\n")
print("updated", [(m["model"], m["qualified"], len(m["capabilities"])) for m in models if m["qualified"]])
PY

$PY -m osiris_cli.source_provenance --root . --node node-beta --out artifacts/provenance/beta.json > /dev/null
DIGEST=$($PY -c "import json; print(json.load(open('artifacts/provenance/beta.json'))['runtime_source']['manifest_sha256'])")
REV=$(git rev-parse HEAD)
$PY - <<PY
import json
from cryptography.hazmat.primitives.asymmetric import ed25519
from osiris_cli import capability_registry as cr
from osiris_cli.edge_ipc_client import get_private_key, get_public_key_bytes

priv = get_private_key()
pub = ed25519.Ed25519PublicKey.from_public_bytes(get_public_key_bytes())
ident = cr.identity_for(
    logical_node_id="node-beta",
    physical_device="WSL2 x86_64 workstation",
    physical_identity_material="substrate=wsl2;arch=x86_64;platform=Linux-6.18.58.1-microsoft-standard-WSL2-x86_64",
    runtime_identity="WSL2; Python 3.14.4; x86_64; 24 CPUs",
    public_key=pub,
)
models = []
for item in json.load(open("artifacts/capabilities/beta-models.json")):
    models.append(cr.ModelCapability(item["model"], item["digest"], tuple(item["capabilities"]),
                                     item["qualified"], item["qualification_evidence_sha256"]))
ad = cr.discover("node-beta", "wsl2", source_revision="$REV", source_digest="$DIGEST",
                 identity=ident, models=tuple(models), sequence=14, ttl_s=300,
                 protocols=("osiris.edge-ipc.v1", "osiris.task-receipt.1.1"))
signed = cr.sign(ad, priv)
open("artifacts/capabilities/beta-signed.json", "w").write(json.dumps(signed.to_dict(), indent=2, sort_keys=True) + "\n")
print("signed_sequence", signed.sequence, "manifest", signed.manifest_sha256)
PY

$PY - <<'PY'
import json, time
from cryptography.hazmat.primitives.asymmetric import ed25519
from osiris_cli import capability_registry as cr
from osiris_cli.edge_ipc_client import get_public_key_bytes
reg = cr.CapabilityRegistry("artifacts")
ad = cr.Advertisement(**json.load(open("artifacts/capabilities/beta-signed.json")))
pub = ed25519.Ed25519PublicKey.from_public_bytes(get_public_key_bytes())
reg.add(ad, pub)
print("registry_rows", len(reg.rows()), "latest_sequence", reg.latest("node-beta").sequence)
PY
