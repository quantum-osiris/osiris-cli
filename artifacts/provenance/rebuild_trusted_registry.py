import json
import pathlib

from osiris_cli.capability_registry import Advertisement, CapabilityRegistry, TrustStore

home = pathlib.Path.home() / ".osiris"
registry_path = home / "capabilities" / "registry.jsonl"
if registry_path.exists():
    registry_path.replace(registry_path.with_name("registry-legacy.jsonl"))
registry = CapabilityRegistry(home)
trust = TrustStore(home)
rows = []
for path in ("/home/osiris/src/quantum-osiris/osiris-cli/artifacts/capabilities/beta-signed.json",
             "/home/osiris/src/quantum-osiris/osiris-cli/artifacts/capabilities/alpha-signed-4.json"):
    advertisement = Advertisement(**json.load(open(path)))
    row = registry.add_trusted(advertisement, trust, now_epoch_s=advertisement.observed_epoch_s)
    rows.append({"node": advertisement.node, "sequence": advertisement.sequence,
                 "signing_key_sha256": advertisement.identity.signing_key_sha256,
                 "body_sha256": row["body_sha256"]})
print(json.dumps({"schema": "osiris.trusted-registry/v1", "path": str(registry.path),
                  "nodes": registry.nodes(), "rows": rows,
                  "trust": {"node-alpha": trust.fingerprint("node-alpha"),
                            "node-beta": trust.fingerprint("node-beta")}}, indent=2, sort_keys=True))
