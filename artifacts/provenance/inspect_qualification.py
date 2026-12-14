import json
import pathlib

for path in ("artifacts/qualification/beta-llama3.2-3b.json",
             "artifacts/qualification/beta-qwen2.5-coder-7b.json",
             "artifacts/qualification/alpha-llama3.2-3b.json"):
    if not pathlib.Path(path).is_file():
        print(path, "MISSING")
        continue
    data = json.loads(pathlib.Path(path).read_text())
    print(path, data.get("schema"), "qualified", data.get("qualified"),
          "passed", data.get("passed_roles"), "manifest",
          str(data.get("evaluation_manifest_sha256"))[:12],
          "valid", data.get("valid_until_epoch_s"), "mem", data.get("memory"))
    for role in data.get("roles", []):
        failed = [(task["task_id"], str(task.get("detail"))[:70])
                  for task in role.get("tasks", []) if not task.get("passed")]
        print(" ", role["role"], role["passed"],
              str(role["passed_tasks"]) + "/" + str(role["total_tasks"]),
              role["failure_rate"], role["latency_ms"], failed)
