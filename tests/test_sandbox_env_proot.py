"""The bench sandbox drops proot path variables this filesystem cannot see
(2026-12-05: OSIRIS in proot-distro on the Fold8 inherited the outer PROOT_LOADER,
a Termux host path, and the inner proot stopped with "loader not found")."""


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
    assert env["PROOT_NO_SECCOMP"] == "1"      # non-path proot settings still pass
