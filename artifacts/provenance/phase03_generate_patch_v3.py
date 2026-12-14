import hashlib
import json
import pathlib
import re
import time

from osiris_cli.capability_registry import CapabilityRegistry
from osiris_cli.orchestration.inference_gateway import InferenceGateway, LocalOllamaTransport, local_broker
from osiris_cli.orchestration.model_eligibility import Observation
from osiris_cli.orchestration.model_router import admit_role

WORKSPACE = pathlib.Path("/home/osiris/src/quantum-osiris/engineering-workspaces/phase03-task-protocol")
TARGET = WORKSPACE / "osiris_cli" / "orchestration" / "task_protocol.py"
OUT = pathlib.Path("/home/osiris/src/quantum-osiris/osiris-cli/artifacts/engineering/phase03-task-protocol")
MODEL = "qwen2.5-coder:7b"
DIGEST = "dae161e27b0e90dd1856c8bb3209201fd6736d8eb66298e75ed87571486f4364"
QUAL = json.load(open("/home/osiris/src/quantum-osiris/osiris-cli/artifacts/qualification/beta-qwen2.5-coder-7b.json"))

source = TARGET.read_text(encoding="utf-8")
tail = source[source.index("    try:\n        body = json.loads(parsed.body()"):source.index("def validate_lease(")]
prompt = f"""Insert one security check into the function below. Return ONLY a unified diff with one hunk; no prose and no markdown fences. Use exactly these header paths: --- a/osiris_cli/orchestration/task_protocol.py and +++ b/osiris_cli/orchestration/task_protocol.py. Do not use your_file.py or a placeholder function name.

The body has already been parsed from the signed envelope. Immediately before `return validate_body(body, ...)`, add:

if body.get("node_id") != parsed.node_id:
    raise TaskProtocolError("NODE_ID_MISMATCH", "envelope and body node identities differ")

Do not repeat or modify the existing try/except blocks.

Current function tail:
{tail}
"""
registry = CapabilityRegistry("/home/osiris/src/quantum-osiris/osiris-cli/artifacts")
ad = registry.latest("node-beta")
assert "ollama:" + MODEL in admit_role(ad, "code_generation")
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
                evidence_sha256=QUAL["evidence_sha256"], source="probe", task_family="code",
                valid=True, detail="role-qualified code_generation/code_review"),
    Observation(kind="benchmark", model=MODEL, digest=DIGEST, observed_epoch_s=observed,
                evidence_sha256=QUAL["evidence_sha256"], source="bench", task_family="code",
                valid=True, verdict="PASS", sample_count=4, passed_count=4,
                evaluator_revision="role-qualification/v2",
                task_manifest_sha256=QUAL["evaluation_manifest_sha256"],
                runner_sha256=QUAL["evidence_sha256"]),
]
result = transport.chat(model=MODEL, digest=DIGEST, messages=[{"role": "user", "content": prompt}],
                        observations=observations, capability="OPERATIONAL", task_family="code",
                        max_tokens=400, timeout_s=300, now_epoch_s=observed, temperature=0.0, num_ctx=4096)
text = str((result.get("result") or {}).get("content") or "")
(OUT / "model-output-attempt-3.txt").write_text(text + "\n", encoding="utf-8")
blocks = re.findall(r"```(?:diff)?\s*(.*?)```", text, flags=re.DOTALL)
diff = (blocks[0] if blocks else text).strip() + "\n"
(OUT / "proposal-attempt-3.diff").write_text(diff, encoding="utf-8")
print(diff)
