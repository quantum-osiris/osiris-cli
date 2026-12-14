import base64
import json
import pathlib

from cryptography.hazmat.primitives.asymmetric import ed25519

from osiris_cli.capability_registry import TrustStore, public_key_sha256
from osiris_cli.edge_ipc_client import get_public_key_bytes

home = pathlib.Path.home() / ".osiris"
trust = TrustStore(home)
beta = ed25519.Ed25519PublicKey.from_public_bytes(get_public_key_bytes())
alpha_raw = pathlib.Path("/home/osiris/src/quantum-osiris/osiris-cli/artifacts/capabilities/alpha-capability-public.pub").read_bytes()
alpha = ed25519.Ed25519PublicKey.from_public_bytes(alpha_raw)
rows = []
for node, key in (("node-beta", beta), ("node-alpha", alpha)):
    try:
        rows.append(trust.enroll(node, key, authorized_by="phase03-directive-ACT-08"))
    except Exception as exc:
        rows.append({"node": node, "existing": type(exc).__name__})
print(json.dumps({"schema": "osiris.trust-enrollment/v1", "path": str(trust.path),
                  "rows": rows, "fingerprints": {
                      "node-beta": trust.fingerprint("node-beta"),
                      "node-alpha": trust.fingerprint("node-alpha")}}, indent=2, sort_keys=True))
