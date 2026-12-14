import hashlib
import json
import pathlib

base = pathlib.Path("/home/osiris/src/quantum-osiris/osiris-cli")
prov = base / "artifacts" / "provenance"
quals = base / "artifacts" / "qualification"
eng = base / "artifacts" / "engineering" / "phase03-task-protocol"
graph = json.loads((eng / "graph" / "summary.json").read_text())
quarantine = json.loads((base / "artifacts" / "quarantine" / "acp-terminal-20261214-report.json").read_text())
comparison = json.loads((prov / "compare-phase03.json").read_text())


def sha(path):
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()


def qual(name):
    return json.loads((quals / name).read_text())


out = {
    "schema": "osiris.phase03-evidence/v1",
    "source": {
        "beta": {"head": "f93333cee91d299d10aac5c5021bfd29a8540713",
                 "manifest": "ac7168be88608d153017430700dec8d85ebf47dd52739ea7120d8e5f39bdd53a",
                 "files": 240,
                 "recovery_bundle_sha256": sha(prov / "beta-recovery-phase03.tgz")},
        "alpha": {"head": "5a5a077fcb3127b986e21ec62ab6009dcaa28e4d",
                  "manifest": "ac7168be88608d153017430700dec8d85ebf47dd52739ea7120d8e5f39bdd53a",
                  "files": 240,
                  "recovery_bundle_sha256": sha(prov / "alpha-recovery-phase03.tgz")},
        "comparison": comparison,
        "quarantine": {"archive_sha256": quarantine["archive_sha256"],
                       "files": quarantine["file_count"],
                       "terminal_import_after": quarantine["terminal_import_after"]},
    },
    "alpha_environment": {"python": "3.14.10", "pytest": "9.2.0",
                          "install": "pure-Python pytest stack copied into user site and Termux site-packages",
                          "phase03_suite": {"passed": 147, "failed": 0},
                          "broader_suite": {"passed": 74, "skipped": 2, "unsupported": 6,
                                            "reason": "Android exec policy classifies cat read as ASK, not ALLOW"}},
    "qualification": {
        "beta": {name: {"qualified": qual(name)["qualified"],
                        "passed_roles": qual(name)["passed_roles"],
                        "failed_roles": qual(name)["failed_roles"],
                        "evidence": qual(name)["evidence_sha256"],
                        "manifest": qual(name)["evaluation_manifest_sha256"]}
                 for name in ("beta-llama3.2-3b.json", "beta-qwen2.5-coder-7b.json")},
        "alpha": {"llama3.2:3b": {"qualified": qual("alpha-llama3.2-3b.json")["qualified"],
                                  "passed_roles": qual("alpha-llama3.2-3b.json")["passed_roles"],
                                  "failed_roles": qual("alpha-llama3.2-3b.json")["failed_roles"],
                                  "evidence": qual("alpha-llama3.2-3b.json")["evidence_sha256"]}},
    },
    "accelerator": json.loads((quals / "beta-accelerator.json").read_text()),
    "engineering": {
        "graph": graph,
        "diff_sha256": sha(eng / "proposal-final.diff"),
        "model_output_sha256": sha(eng / "model-output-attempt-3.txt"),
        "pre_image_sha256": sha(eng / "pre-image.py"),
        "post_image_sha256": sha(eng / "post-image.py"),
        "live_post_image_sha256": sha(base / "osiris_cli" / "orchestration" / "task_protocol.py"),
        "knowledge_rows": {"superseded": "b7a1911b090a6f79175230807696fc9fafbc153ccae84b2484912d82be2fede8",
                           "corrected": "25541686b80a8d0a2d3929fd3c57602b2bd363d20b807b281b20a600431f8698"},
        "failed_cli_runs": {"eng-46478be75dce": "PATCH_EMPTY", "eng-2ebb856492c1": "BAD_PATCH",
                             "eng-fd26b6383d91": "PATCH_CONTEXT", "eng-690585006cb5": "PATCH_EMPTY",
                             "eng-bed21b9c2eea": "PATCH_EMPTY", "eng-e0ff7bca977a": "PATCH_EMPTY"},
    },
    "trust": {"node-beta": "214ed119bb1f9d13c79b4cee28a729fd0df8d8d2fff08e8dccf1ea0b441f2b10",
              "node-alpha": "6769c654910c990b4aa3dd42435aaa40b02db6481db89726108fa3b24d9715ba"},
}
(prov / "phase03-summary.json").write_text(json.dumps(out, indent=2, sort_keys=True) + "\n")
print(json.dumps(out, indent=2, sort_keys=True)[:2000])
