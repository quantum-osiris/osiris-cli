import hashlib
import json
import pathlib

base = pathlib.Path("/home/osiris/src/quantum-osiris/osiris-cli/artifacts/engineering/phase03-task-protocol")
graph = json.loads((base / "graph" / "summary.json").read_text())
diff = (base / "proposal-final.diff").read_text()
qual = json.loads(pathlib.Path("/home/osiris/src/quantum-osiris/osiris-cli/artifacts/qualification/beta-qwen2.5-coder-7b.json").read_text())


def sha(data):
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode()).hexdigest()


proposal = {
    "schema": "osiris.engineering-proposal/v1",
    "proposal_id": "prop-" + sha(diff)[:12],
    "repository": graph["workspace"],
    "workspace": graph["workspace"],
    "target": "osiris_cli/orchestration/task_protocol.py",
    "modified_file_allowlist": ["osiris_cli/orchestration/task_protocol.py"],
    "original_source_digests": {"osiris_cli/orchestration/task_protocol.py": graph["original_sha256"]},
    "proposed_diff": diff,
    "proposed_diff_sha256": sha(diff),
    "expected_post_image_sha256": graph["post_image_sha256"],
    "required_regression_commands": [
        ["python3", "-m", "pytest", "-q", "tests/test_task_protocol.py", "tests/test_task_protocol_phase03.py"]
    ],
    "expected_postconditions": ["tests exit 0", "post-image digest matches"],
    "policy_digest": graph["runs"][0]["policy_sha256"],
    "intent_digest": graph["runs"][0]["action_digest"],
    "authorization": graph["authorization"],
    "leases": graph["runs"],
    "model": {"model": "qwen2.5-coder:7b",
              "digest": "dae161e27b0e90dd1856c8bb3209201fd6736d8eb66298e75ed87571486f4364",
              "qualification_evidence_sha256": qual["evidence_sha256"],
              "roles": qual["passed_roles"]},
    "baseline": {"test": "tests/test_task_protocol_phase03.py", "result": "FAILED",
                 "failure": "DID NOT RAISE TaskProtocolError"},
    "verification": {"result": "VERIFIED", "post_image_sha256": graph["post_image_sha256"],
                     "tests": "9 passed"},
    "proposal_digest": "",
}
body = {key: value for key, value in proposal.items() if key != "proposal_digest"}
proposal["proposal_digest"] = sha(json.dumps(body, sort_keys=True, separators=(",", ":")))
(base / "proposal.json").write_text(json.dumps(proposal, indent=2, sort_keys=True) + "\n")
print(json.dumps({"proposal_id": proposal["proposal_id"], "proposal_digest": proposal["proposal_digest"],
                  "diff_sha256": proposal["proposed_diff_sha256"]}, indent=2))
