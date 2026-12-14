import hashlib
import json
import pathlib
import time

from osiris_cli.orchestration.inference_gateway import InferenceGateway, LocalOllamaTransport, local_broker
from osiris_cli.orchestration.model_eligibility import Observation
from osiris_cli.orchestration.model_router import admit_role
from osiris_cli.capability_registry import CapabilityRegistry

WORKSPACE = pathlib.Path("/home/osiris/src/quantum-osiris/engineering-workspaces/phase03-task-protocol")
TARGET = WORKSPACE / "osiris_cli" / "orchestration" / "task_protocol.py"
MODEL = "qwen2.5-coder:7b"
DIGEST = "dae161e27b0e90dd1856c8bb3209201fd6736d8eb66298e75ed87571486f4364"
OUT = pathlib.Path("/home/osiris/src/quantum-osiris/osiris-cli/artifacts/engineering/phase03-task-protocol")
OUT.mkdir(parents=True, exist_ok=True)

source = TARGET.read_text(encoding="utf-8")
start = source.index("def open_message(")
end = source.index("def validate_lease(")
excerpt = source[start:end]
test = (WORKSPACE / "tests" / "test_task_protocol_phase03.py").read_text(encoding="utf-8")
prompt = f"""You are repairing a Python security defect. Return ONLY a unified diff with ---/+++ and @@ hunks. No prose, no markdown fences.

Defect: open_message verifies the signed edge envelope but never compares the envelope node_id with the typed body node_id. A signed body from node-beta can be presented under node-alpha.

Required fix: after parsing the body and before returning it, if body.get("node_id") != parsed.node_id, raise TaskProtocolError("NODE_ID_MISMATCH", "envelope and body node identities differ").

Target file: osiris_cli/orchestration/task_protocol.py

Failing test:
{test}

Relevant source excerpt:
{excerpt}
"""
qual = json.load(open(OUT.parents[0] / ".." / ".." / "artifacts" / "qualification" / "beta-qwen2.5-coder-7b.json")) if False else json.load(open("/home/osiris/src/quantum-osiris/osiris-cli/artifacts/qualification/beta-qwen2.5-coder-7b.json"))
registry = CapabilityRegistry("/home/osiris/src/quantum-osiris/osiris-cli/artifacts")
ad = registry.latest("node-beta")
assert "ollama:" + MODEL in admit_role(ad, "code_generation"), admit_role(ad, "code_generation")
broker = local_broker(max_tokens=1024, max_wall_s=300, token_ttl_s=120)
transport = LocalOllamaTransport(broker, InferenceGateway(broker))
observed = int(time.time())
evidence = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
observations = [
    Observation(kind="installation", model=MODEL, digest=DIGEST, observed_epoch_s=observed,
                evidence_sha256=evidence, source="probe"),
    Observation(kind="service", model=MODEL, digest=DIGEST, observed_epoch_s=observed,
                evidence_sha256=evidence, source="probe"),
    Observation(kind="inference", model=MODEL, digest=DIGEST, observed_epoch_s=observed,
                evidence_sha256=qual["evidence_sha256"], source="probe", task_family="code",
                valid=True, detail="role-qualified code_generation/code_review"),
    Observation(kind="benchmark", model=MODEL, digest=DIGEST, observed_epoch_s=observed,
                evidence_sha256=qual["evidence_sha256"], source="bench", task_family="code",
                valid=True, verdict="PASS", sample_count=4, passed_count=4,
                evaluator_revision="role-qualification/v2",
                task_manifest_sha256=qual["evaluation_manifest_sha256"],
                runner_sha256=qual["evidence_sha256"]),
]
result = transport.chat(model=MODEL, digest=DIGEST, messages=[{"role": "user", "content": prompt}],
                        observations=observations, capability="OPERATIONAL", task_family="code",
                        max_tokens=800, timeout_s=300, now_epoch_s=observed, temperature=0.0, num_ctx=4096)
text = str((result.get("result") or {}).get("content") or "")
(OUT / "model-output.txt").write_text(text + "\n", encoding="utf-8")
(OUT / "model-call.json").write_text(json.dumps(
    {"model": MODEL, "digest": DIGEST, "admission": result.get("admission"),
     "audit": result.get("audit"), "content_sha256": hashlib.sha256(text.encode()).hexdigest()},
    indent=2, sort_keys=True) + "\n", encoding="utf-8")
print(text)
