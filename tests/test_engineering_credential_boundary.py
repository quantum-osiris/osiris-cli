"""The local engineering pipeline does not call QPU providers and uses fixed CLI argv."""

from pathlib import Path

from osiris_cli import vercel_deploy


def test_local_engineering_source_has_no_qpu_calls():
    source = Path(__file__).resolve().parents[1] / "osiris_cli" / "engineering_lifecycle.py"
    text = source.read_text(encoding="utf-8").lower()
    for needle in ("bluequbit", "qiskit", "quantinuum", "ibm_quantum", "ibm_provider"):
        assert needle not in text
    intake = (Path(__file__).resolve().parents[1] / "osiris_cli" / "engineering_intake.py").read_text().lower()
    for needle in ("bluequbit", "quantinuum", "ibm_quantum"):
        assert needle not in intake


def test_vercel_commands_are_fixed_argv_without_shell_operators():
    plan = {"target": "preview", "steps": ["pull", "build", "deploy"]}
    commands = vercel_deploy.commands_for(plan)
    assert commands
    for argv in commands:
        assert isinstance(argv, tuple)
        assert all(isinstance(token, str) and token for token in argv)
        assert not any(token in ("|", "||", "&&", ";", ">", "<", "`") for token in argv)
