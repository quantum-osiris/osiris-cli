import json
import pathlib

from cryptography.hazmat.primitives.asymmetric import ed25519

from osiris_cli.capability_registry import TrustStore

home = pathlib.Path.home() / ".osiris"
trust = TrustStore(home)
alpha = ed25519.Ed25519PublicKey.from_public_bytes(
    (home / "capability-key" / "ed25519_public.pub").read_bytes())
beta = ed25519.Ed25519PublicKey.from_public_bytes(
    pathlib.Path("/sdcard/Download/beta-edge-public.pub").read_bytes())
rows = []
for node, key in (("node-alpha", alpha), ("node-beta", beta)):
    try:
        rows.append(trust.enroll(node, key, authorized_by="phase03-directive-ACT-08"))
    except Exception as exc:
        rows.append({"node": node, "existing": type(exc).__name__})
print(json.dumps({"path": str(trust.path), "rows": rows,
                  "alpha": trust.fingerprint("node-alpha"),
                  "beta": trust.fingerprint("node-beta")}, indent=2, sort_keys=True))
pathlib.Path("/sdcard/Download/alpha-trust-enrollment.json").write_text(
    json.dumps({"rows": rows, "path": str(trust.path)}, indent=2, sort_keys=True) + "\n")
