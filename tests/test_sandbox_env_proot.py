"""Sandbox PRoot & CPython audit-hook containment tests + unmarked paste-burst tests.

1. Unreachable outer PROOT_LOADER paths are dropped from _sandbox_env.
2. _detect_proot() NEVER generates an unsandboxed proot_shim or osiris_proot_shim wrapper,
   and blocks nested ptrace (TracerPid != 0) deterministically with SANDBOX_BLOCKED.
3. _run_sandboxed_test_inner() blocks dynamically constructed writes/reads to the real
   home directory even when OS-level proot is unavailable.
4. Large unmarked multi-line paste bursts (>= 5 lines) coalesce into a single
   unknown-transport Held message (`pasted=False`, `learnable=False`), and KeyboardInterrupt
   during held dispatch clears remaining queued items cleanly without crashing the REPL.
"""
from __future__ import annotations


def test_unreachable_proot_paths_are_dropped_and_reachable_ones_kept(tmp_path, monkeypatch):
    import osiris_termux_console as otc

    loader = tmp_path / "loader"
    loader.write_bytes(b"")
    monkeypatch.setenv("PROOT_LOADER", str(tmp_path / "host-only" / "loader"))
    monkeypatch.setenv("PROOT_TMP_DIR", str(tmp_path))
    monkeypatch.setenv("PROOT_LOADER_32", str(loader))
    monkeypatch.setenv("PROOT_NO_SECCOMP", "1")
    env = otc._sandbox_env(str(tmp_path))
    assert "PROOT_LOADER" not in env
    assert env["PROOT_LOADER_32"] == str(loader)
    assert env["PROOT_TMP_DIR"] == str(tmp_path)
    assert env["PROOT_NO_SECCOMP"] == "1"


def test_detect_proot_never_creates_proot_shim_and_blocks_nested_tracer(tmp_path, monkeypatch):
    import osiris_termux_console as otc

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("PROOT_BIN", raising=False)
    monkeypatch.setattr(otc.shutil, "which", lambda _name: None)

    detected = otc._detect_proot()
    assert detected == ""
    assert not (fake_home / ".osiris" / "bin" / "proot_shim").exists()

    # Simulate nested ptrace (TracerPid: 4242)
    fake_status = tmp_path / "proc_status"
    fake_status.write_text("Name:\tpython3\nTracerPid:\t4242\n", encoding="utf-8")
    fake_proot = tmp_path / "proot"
    fake_proot.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_proot.chmod(0o755)
    monkeypatch.setenv("PROOT_BIN", str(fake_proot))

    assert otc._detect_proot(status_path=str(fake_status)) == ""
    diag = otc.diagnose_proot_sandbox(status_path=str(fake_status))
    assert diag["status"] == "SANDBOX_BLOCKED"
    assert "TracerPid=4242" in diag["reason"]


def test_sandbox_audithook_blocks_dynamic_home_escape_without_proot(tmp_path, monkeypatch):
    import osiris_termux_console as otc

    protected_dir = tmp_path / "protected_home"
    protected_dir.mkdir()
    secret_target = protected_dir / "escape_marker.txt"

    monkeypatch.setattr(otc, "PROOT_BIN", "")
    monkeypatch.setattr(otc, "_detect_proot", lambda status_path="/proc/self/status": "")
    monkeypatch.setattr(otc, "SANDBOX_PROTECTED_PREFIX", str(protected_dir))

    module_code = "def add(a, b):\n    return a + b\n"
    # Concatenate target path dynamically so static literal AST check does not see a literal
    p1 = str(protected_dir)[:10]
    p2 = str(protected_dir)[10:]
    escape_test = (
        "import os\n"
        "from mod import add\n"
        "def test_proposal():\n"
        f"    target = {p1!r} + {p2!r} + os.sep + 'escape_marker.txt'\n"
        "    f = open(target, 'w')\n"
        "    f.write('escaped')\n"
        "    f.close()\n"
        "    assert add(1, 2) == 3\n"
    )
    ok, out = otc._run_sandboxed_test_inner("mod.py", module_code, escape_test, timeout=10)
    assert ok is False
    assert "SYS-025 sandbox blocked" in out
    assert not secret_target.exists()


def test_unmarked_multiline_burst_coalesces_as_single_unknown_transport_message():
    from osiris_cli import living, osiris_repl
    from osiris_cli.living import Held, Osiris

    o = Osiris.__new__(Osiris)
    o.held, out = [], []
    o.out = out.append

    mermaid_burst = "\n".join([
        "```mermaid",
        "flowchart TD",
        "  subgraph Untrusted",
        "    KBD[Keyboard]",
        "    LLM[Model]",
        "  end",
        "```",
        "",
    ])
    o._hold(living.keys_typed(mermaid_burst))
    assert len(o.held) == 1
    assert o.held[0].pasted is False
    assert o.held[0].transport == "unknown"
    assert "flowchart TD" in o.held[0] and "KBD[Keyboard]" in o.held[0]
    assert "coalesced as one unknown-transport message" in "".join(out)

    # Verify dispatch_held routes coalesced multiline unknown-transport directly to conversation, never command router
    seen = []
    orig_talk = osiris_repl.handle_livlm_prompt
    orig_safe = osiris_repl.safe_dispatch
    try:
        osiris_repl.handle_livlm_prompt = lambda _state, msg: seen.append(("talk", msg, getattr(msg, "transport", None), getattr(msg, "pasted", None)))
        osiris_repl.safe_dispatch = lambda _state, msg: seen.append(("cmd", msg))
        osiris_repl.dispatch_held(None, Held("/apply\nline2\nline3\nline4\nline5", transport="unknown"))
    finally:
        osiris_repl.handle_livlm_prompt = orig_talk
        osiris_repl.safe_dispatch = orig_safe
    assert len(seen) == 1
    assert seen[0][0] == "talk" and seen[0][2] == "unknown" and seen[0][3] is False


def _audithook_only(monkeypatch, otc):
    monkeypatch.setattr(otc, "PROOT_BIN", "")
    monkeypatch.setattr(otc, "_detect_proot", lambda status_path="/proc/self/status": "")


def test_sandbox_audithook_blocks_os_open_writes_and_process_creation(tmp_path, monkeypatch):
    """PR #114 review: os.open(O_WRONLY|O_CREAT), os.execv and os.posix_spawn got past the hook."""
    import shutil

    import osiris_termux_console as otc

    _audithook_only(monkeypatch, otc)
    outside = tmp_path / "outside"
    outside.mkdir()
    module_code = "def add(a, b):\n    return a + b\n"
    sh = shutil.which("sh") or "/bin/sh"
    bodies = {
        "os_open": "    fd = os.open(T + '/os_open', os.O_WRONLY | os.O_CREAT, 0o644)\n"
                   "    os.write(fd, b'x')\n    os.close(fd)\n",
        "execv": f"    os.execv({sh!r}, ['sh', '-c', 'echo x > ' + T + '/execv'])\n",
        "posix_spawn": f"    pid = os.posix_spawn({sh!r}, ['sh', '-c', 'echo x > ' + T + '/spawn'], dict(os.environ))\n"
                       "    os.waitpid(pid, 0)\n",
    }
    for name, body in bodies.items():
        test_code = (f"import os\nfrom mod import add\nT = {str(outside)!r}\n"
                     "def test_proposal():\n    assert add(1, 2) == 3\n" + body)
        ok, out = otc._run_sandboxed_test_inner("mod.py", module_code, test_code, timeout=10)
        assert ok is False, name
        assert "SYS-025 sandbox blocked" in out, name
    assert sorted(p.name for p in outside.iterdir()) == []


def test_sandbox_audithook_still_passes_a_test_that_writes_inside_its_tmpdir(monkeypatch):
    import osiris_termux_console as otc

    _audithook_only(monkeypatch, otc)
    module_code = "def add(a, b):\n    return a + b\n"
    test_code = (
        "import os\nfrom mod import add\n"
        "def test_proposal():\n"
        "    fd = os.open('scratch.txt', os.O_WRONLY | os.O_CREAT, 0o644)\n"
        "    os.write(fd, b'ok')\n    os.close(fd)\n"
        "    with open('scratch.txt') as f:\n        assert f.read() == 'ok'\n"
        "    assert add(1, 2) == 3\n"
    )
    ok, out = otc._run_sandboxed_test_inner("mod.py", module_code, test_code, timeout=10)
    assert ok is True, out


def test_static_gate_rejects_private_process_and_socket_modules():
    import osiris_termux_console as otc

    for mod in ("_posixsubprocess", "_socket", "_ctypes"):
        assert "disallowed import" in (otc._static_ast_check(f"import {mod}\n") or ""), mod


def test_diagnose_proot_sandbox_classifies_audithook_as_defense_in_depth_and_blocks_untrusted(
    tmp_path, monkeypatch
):
    import osiris_termux_console as otc

    fake_status = tmp_path / "proc_status_clean"
    fake_status.write_text("Name:\tpython3\nTracerPid:\t0\n", encoding="utf-8")

    # 1. Without proot off Termux: MUST report DEFENSE_IN_DEPTH_ONLY (never SANDBOX_READY)
    monkeypatch.delenv("PROOT_BIN", raising=False)
    monkeypatch.delenv("OSIRIS_REQUIRE_OS_SANDBOX", raising=False)
    monkeypatch.setattr(otc, "PROOT_BIN", "")
    monkeypatch.setattr(otc, "_find_raw_proot_binary", lambda: "")
    monkeypatch.setattr(otc, "_detect_proot", lambda status_path="/proc/self/status": "")
    monkeypatch.setattr(
        otc.os.path,
        "exists",
        lambda p, _orig=otc.os.path.exists: False if str(p).startswith("/data/data/com.termux") else _orig(p),
    )

    diag = otc.diagnose_proot_sandbox(status_path=str(fake_status))
    assert diag["status"] == "DEFENSE_IN_DEPTH_ONLY"
    assert diag["status"] != "SANDBOX_READY"
    assert diag["containment_mode"] == "CPYTHON_AUDIT_HOOK"
    assert diag["os_isolation"] is False
    assert diag["untrusted_execution_allowed"] is False
    assert diag["security_class"] == "DEFENSE_IN_DEPTH"

    # Untrusted execution MUST fail closed before spawning any subprocess
    spawned = []
    monkeypatch.setattr(
        otc,
        "_run_limited",
        lambda *a, **kw: spawned.append(a) or (0, "SANDBOX_PROBE_OK", False),
    )
    probe_reason = otc._sandbox_probe(timeout=5, untrusted=True)
    assert probe_reason is not None and "OS containment required" in probe_reason
    assert spawned == []

    module_code = "def add(a, b):\n    return a + b\n"
    test_code = "from mod import add\ndef test_proposal():\n    assert add(1, 2) == 3\n"
    ok, out = otc._run_sandboxed_test_inner(
        "mod.py", module_code, test_code, timeout=5, untrusted=True
    )
    assert ok is False
    assert "OS containment required for untrusted execution" in out
    assert spawned == []

    # OSIRIS_REQUIRE_OS_SANDBOX=1 enforces OS containment even when untrusted=False
    monkeypatch.setenv("OSIRIS_REQUIRE_OS_SANDBOX", "1")
    ok_env, out_env = otc._run_sandboxed_test_inner("mod.py", module_code, test_code, timeout=5)
    assert ok_env is False
    assert "OS containment required" in out_env
    assert spawned == []
    monkeypatch.delenv("OSIRIS_REQUIRE_OS_SANDBOX", raising=False)

    # 2. With a real executable proot binary and writable PROOT_TMP_DIR: SANDBOX_READY + OS_CONTAINMENT
    fake_proot = tmp_path / "proot"
    fake_proot.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_proot.chmod(0o755)
    monkeypatch.setenv("PROOT_TMP_DIR", str(tmp_path))
    monkeypatch.setattr(otc, "_find_raw_proot_binary", lambda: str(fake_proot))

    diag_ready = otc.diagnose_proot_sandbox(status_path=str(fake_status))
    assert diag_ready["status"] == "SANDBOX_READY"
    assert diag_ready["containment_mode"] == "PROOT_OS_SANDBOX"
    assert diag_ready["os_isolation"] is True
    assert diag_ready["untrusted_execution_allowed"] is True
    assert diag_ready["security_class"] == "OS_CONTAINMENT"
