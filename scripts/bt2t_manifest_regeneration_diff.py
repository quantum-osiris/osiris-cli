"""BT2T manifest regeneration diagnostic: field-by-field diff of committed vs regenerated manifests.

See docs/research/BT2T_MANIFEST_REPRODUCIBILITY.md. Read-only: it never writes a manifest.

Usage: python scripts/bt2t_manifest_regeneration_diff.py REPO_ROOT  (env vars such as OPENBLAS_NUM_THREADS are inherited)
Prints one JSON object: environment + differing leaf paths per manifest.
"""
import importlib.util
import json
import os
import platform
import sys
from pathlib import Path

root = Path(sys.argv[1]).resolve()
TARGETS = {
    "bt2t002": ("experiments/bt2t_primitives", "verify_bt2t002", "build_manifest_bt2t002", ["bt2t_mul", "bt2t_qft"]),
    "bt2t003": ("experiments/bt2t_plaquette", "verify_bt2t003", "build_manifest_bt2t003", []),
    "bt2t004": ("experiments/bt2t_multiplaquette", "verify_bt2t004", "build_manifest_bt2t004", []),
}


def load(d, name):
    if str(d) not in sys.path:
        sys.path.insert(0, str(d))
    spec = importlib.util.spec_from_file_location(name, d / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def leaves(x, path=""):
    if isinstance(x, dict):
        for k, v in x.items():
            yield from leaves(v, f"{path}/{k}")
    elif isinstance(x, list):
        for i, v in enumerate(x):
            yield from leaves(v, f"{path}[{i}]")
    else:
        yield path, x


import numpy as np  # noqa: E402

out = {"env": {"python": sys.version.split()[0], "machine": platform.machine(), "numpy": np.__version__,
               "OPENBLAS_NUM_THREADS": os.environ.get("OPENBLAS_NUM_THREADS"),
               "cpu_count": os.cpu_count()}}
try:
    from threadpoolctl import threadpool_info
    out["env"]["threadpools"] = [{k: t.get(k) for k in ("internal_api", "version", "num_threads", "architecture")}
                                 for t in threadpool_info()]
except Exception as e:  # noqa: BLE001
    out["env"]["threadpools"] = f"unavailable: {e}"
only = os.environ.get("BT2T_ONLY")
for key, (rel, mod_name, fn, deps) in TARGETS.items():
    if only and key != only:
        continue
    d = root / rel
    for dep in deps:
        load(d, dep)
    mod = load(d, mod_name)
    kwargs = {}
    if key == "bt2t002":
        from qiskit.quantum_info import Operator
        kwargs["u_generic_override"] = Operator(sys.modules["bt2t_mul"].multiplication_circuit_generic()).data
    regen = getattr(mod, fn)(**kwargs)
    saved_text = (d / f"manifest_{key}.json").read_text(encoding="utf-8")
    saved = json.loads(saved_text)
    regen_text = json.dumps(regen, indent=2, sort_keys=True) + "\n"
    a, b = dict(leaves(saved)), dict(leaves(regen))
    diffs = []
    for p in sorted(set(a) | set(b)):
        if a.get(p, "<absent>") != b.get(p, "<absent>"):
            diffs.append({"path": p, "saved": a.get(p, "<absent>"), "regen": b.get(p, "<absent>")})
    out[key] = {"byte_identical": regen_text == saved_text, "n_leaves": len(a), "n_diff": len(diffs),
                "diffs": diffs}
print(json.dumps(out, default=str))
