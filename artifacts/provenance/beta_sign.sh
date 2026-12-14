#!/bin/bash
set -e
cd /home/osiris/src/quantum-osiris/osiris-cli
export PYTHONPATH=$PWD
PY=$HOME/.venvs/osiris/bin/python

$PY -m osiris_cli.source_provenance --root . --node node-beta --out artifacts/provenance/beta.json > /dev/null
DIGEST=$($PY -c "import json; print(json.load(open('artifacts/provenance/beta.json'))['runtime_source']['manifest_sha256'])")
REV=$(git rev-parse HEAD)
echo "source_digest=$DIGEST revision=$REV"

$PY - <<'PY'
import json
from osiris_cli.orchestration.model_router import ollama_installed, ollama_capabilities
models = []
for name, digest in sorted(ollama_installed().items()):
    models.append({"model": name, "digest": digest,
                   "capabilities": ollama_capabilities().get(name, []),
                   "qualified": False, "qualification_evidence_sha256": ""})
open("artifacts/capabilities/beta-models.json", "w").write(json.dumps(models, indent=2) + "\n")
print("models", len(models))
PY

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
                 identity=ident, models=tuple(models), sequence=1, ttl_s=300,
                 protocols=("osiris.edge-ipc.v1", "osiris.task-receipt.1.1"))
signed = cr.sign(ad, priv)
open("artifacts/capabilities/beta-signed.json", "w").write(json.dumps(signed.to_dict(), indent=2, sort_keys=True) + "\n")
print("signed", signed.node, "models", len(signed.models), "manifest", signed.manifest_sha256)
PY
