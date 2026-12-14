import hashlib
import importlib.util
import json
import pathlib
import shutil
import tarfile
import time

HOME = pathlib.Path.home()
REPO = HOME / "src" / "osiris-cli"
STAMP = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
DEST = HOME / ".osiris" / "quarantine" / ("acp-terminal-" + STAMP)
SOURCES = [REPO / "osiris_cli" / "acp" / "terminal", REPO / "tests" / "test_acp_terminal.py"]


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


files = []
for source in SOURCES:
    if source.is_dir():
        for path in sorted(source.rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                files.append(path)
    elif source.is_file():
        files.append(source)

manifest = {
    "schema": "osiris.stale-source-quarantine/v1",
    "created_epoch_s": int(time.time()),
    "repo": str(REPO),
    "reason": "stale ACP terminal feature removed on Node Beta; no active production imports",
    "files": [
        {"original_path": str(path.relative_to(REPO)), "sha256": sha256(path),
         "bytes": path.stat().st_size}
        for path in files
    ],
    "restore": [
        "verify this manifest and the archive SHA-256",
        "copy each file back to its original_path under the repository root",
        "restore only onto a source tree that still declares the ACP terminal entrypoint",
        "run tests/test_acp_terminal.py after restoration",
    ],
    "deletion": "none; originals were moved, not removed",
}
DEST.mkdir(parents=True, exist_ok=True)
for path in files:
    target = DEST / "files" / path.relative_to(REPO)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(path, target)
(DEST / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
archive = DEST / "acp-terminal-quarantine.tgz"
with tarfile.open(archive, "w:gz") as bundle:
    for path in sorted(DEST.rglob("*")):
        if path.is_file() and path != archive:
            bundle.add(path, arcname=path.relative_to(DEST).as_posix())

for source in SOURCES:
    target = DEST / "moved" / source.relative_to(REPO)
    target.parent.mkdir(parents=True, exist_ok=True)
    if source.is_dir():
        shutil.move(str(source), str(target))
    elif source.is_file():
        shutil.move(str(source), str(target))

spec = importlib.util.find_spec("osiris_cli.acp.terminal")
base = importlib.import_module("osiris_cli.acp")
report = {
    "schema": "osiris.stale-source-quarantine-report/v1",
    "quarantine_dir": str(DEST),
    "archive": str(archive),
    "archive_sha256": sha256(archive),
    "file_count": len(manifest["files"]),
    "all_originals_absent": all(not source.exists() for source in SOURCES),
    "terminal_import_after": None if spec is None else spec.origin,
    "acp_package_import_after": getattr(base, "__file__", ""),
    "manifest_sha256": sha256(DEST / "manifest.json"),
}
print(json.dumps(report, indent=2, sort_keys=True))
(DEST / "report.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
pathlib.Path("/sdcard/Download/alpha-quarantine-report.json").write_text(
    json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
