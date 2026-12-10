"""scripts/verify_p0.sh finds the workspace from its own location and stops when it cannot
(2026-12-05: a copy run from $HOME checked $HOME and reported five false failures)."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "verify_p0.sh"
pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _run(script, cwd, **env):
    full = {k: v for k, v in os.environ.items() if k != "OSIRIS_WORKSPACE"}
    full.update(env)
    return subprocess.run(["bash", str(script)], cwd=cwd, env=full, capture_output=True, text=True)


def test_root_comes_from_the_script_location_not_the_cwd(tmp_path):
    ws = tmp_path / "ws"
    (ws / "osiris-cli" / "scripts").mkdir(parents=True)
    script = ws / "osiris-cli" / "scripts" / "verify_p0.sh"
    shutil.copy(SCRIPT, script)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    res = _run(script, elsewhere)
    assert f"Root: {ws.resolve()}" in res.stdout


def test_no_workspace_is_exit_2_not_a_wrong_root(tmp_path):
    loose = tmp_path / "loose"
    loose.mkdir()
    script = loose / "verify_p0.sh"
    shutil.copy(SCRIPT, script)
    res = _run(script, loose)
    assert res.returncode == 2 and "workspace not found" in res.stderr
    assert _run(script, loose, OSIRIS_WORKSPACE=str(tmp_path / "missing")).returncode == 2
