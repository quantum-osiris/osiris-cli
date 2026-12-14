import importlib.metadata
import importlib.util
import os
import shutil
import sys

print("prefix", sys.prefix)
print("executable", sys.executable)
for name in ("pytest", "_pytest", "pluggy", "iniconfig", "packaging", "pygments",
             "cryptography", "rich", "yaml", "networkx"):
    spec = importlib.util.find_spec(name)
    print(name, spec.origin if spec else "MISSING")
for name in ("pytest", "pluggy", "iniconfig", "packaging", "pygments"):
    try:
        print("version", name, importlib.metadata.version(name))
    except importlib.metadata.PackageNotFoundError:
        print("version", name, "MISSING")
print("user_site", "")
print("disk_free_gb", round(shutil.disk_usage(os.path.expanduser("~")).free / 1e9, 2))
with open("/proc/meminfo", encoding="utf-8") as handle:
    for _ in range(3):
        print(handle.readline().strip())
