import json
import subprocess
import time
import urllib.request


def generate(model, num_gpu):
    body = {"model": model, "prompt": "Reply with exactly the single word READY.",
            "stream": False, "options": {"temperature": 0, "num_predict": 32, "num_gpu": num_gpu}}
    request = urllib.request.Request("http://127.0.0.1:11434/api/generate",
                                     data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
    started = time.monotonic()
    with urllib.request.urlopen(request, timeout=180) as response:
        data = json.loads(response.read().decode())
    wall = time.monotonic() - started
    eval_count = int(data.get("eval_count") or 0)
    eval_ns = int(data.get("eval_duration") or 0)
    return {"num_gpu": num_gpu, "answer": str(data.get("response") or "").strip(),
            "wall_ms": int(wall * 1000), "load_ms": int((data.get("load_duration") or 0) / 1e6),
            "eval_count": eval_count, "tokens_per_s": round(eval_count / (eval_ns / 1e9), 2) if eval_ns else 0.0}


def smi():
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.used,utilization.gpu",
                              "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=10)
        return out.stdout.strip()
    except Exception as exc:  # noqa: BLE001
        return f"unavailable: {type(exc).__name__}"


result = {"schema": "osiris.accelerator-probe/v1", "gpu": smi(), "runs": []}
for model in ("llama3.2:3b", "qwen2.5-coder:7b"):
    for num_gpu in (0, 999):
        result["runs"].append({"model": model, "gpu_after": smi(), **generate(model, num_gpu)})
result["gpu_final"] = smi()
print(json.dumps(result, indent=2, sort_keys=True))
