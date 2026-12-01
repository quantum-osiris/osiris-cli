from __future__ import annotations

import json

from osiris_cli import env_check as ec
from osiris_cli import models_cli

SECRET = "sk-test-0123456789abcdef-SECRETVALUE"


def _write(tmp_path, text: str) -> str:
    p = tmp_path / ".env.local"
    p.write_text(text, encoding="utf-8")
    return str(p)


def test_parse_ignores_non_assignments_and_strips_quotes(tmp_path):
    path = _write(tmp_path, f'# c\nexport OPENAI_API_KEY="{SECRET}"\ncurl -H "x: y" https://example\nZENODO_TOKEN=abc\n')
    v = ec.parse_env_file(path)
    assert v == {"OPENAI_API_KEY": SECRET, "ZENODO_TOKEN": "abc"}


def test_audit_never_contains_values_and_flags_typos_and_browser_secrets():
    rep = ec.audit({
        "OPENAI_API_KEY": SECRET,
        "SUPABASE_ACCCESS_TOKEN": SECRET,
        "VEWRCEL_API_TOKEN": SECRET,
        "NEXT_PUBLIC_SERVICE_ROLE_KEY": SECRET,
        "NEXT_PUBLIC_SUPABASE_ANON_KEY": SECRET,
        "ZENODO_TOKEN": "",
    })
    assert SECRET not in json.dumps(rep)
    by = {(i["name"], i["issue"]): i for i in rep["issues"]}
    assert by[("SUPABASE_ACCCESS_TOKEN", "probable_typo")]["suggest"] == "SUPABASE_ACCESS_TOKEN"
    assert by[("VEWRCEL_API_TOKEN", "probable_typo")]["suggest"] == "VERCEL_API_TOKEN"
    assert ("NEXT_PUBLIC_SERVICE_ROLE_KEY", "secret_named_variable_exposed_to_browser") in by
    assert ("NEXT_PUBLIC_SUPABASE_ANON_KEY", "secret_named_variable_exposed_to_browser") not in by
    assert ("ZENODO_TOKEN", "empty_value") in by


def test_vercel_plan_skips_platform_and_unknown_and_never_executes():
    plan = ec.vercel_sync_plan({
        "OPENAI_API_KEY": SECRET,
        "VERCEL_OIDC_TOKEN": SECRET,
        "MYSTERY": SECRET,
        "NEXT_PUBLIC_SUPABASE_ANON_KEY": "anon",
    })
    assert plan["executes"] is False and SECRET not in json.dumps(plan)
    acts = {p["name"]: p for p in plan["plan"]}
    assert acts["OPENAI_API_KEY"]["type"] == "sensitive" and "development" not in acts["OPENAI_API_KEY"]["targets"]
    assert acts["VERCEL_OIDC_TOKEN"]["action"] == "skip"
    assert acts["MYSTERY"]["action"] == "skip"
    assert acts["NEXT_PUBLIC_SUPABASE_ANON_KEY"]["browser_exposed"] is True


def test_verify_without_credentials_makes_no_requests(monkeypatch):
    monkeypatch.setattr(ec, "_http_status", lambda *a, **k: (_ for _ in ()).throw(AssertionError("network used")))
    res = ec.verify_live({})
    assert {r["status"] for r in res if r["provider"] in ("openai", "zenodo", "vercel", "supabase")} == {"not_configured"}


def test_verify_classifies_auth_failure(monkeypatch):
    monkeypatch.setattr(ec, "_http_status", lambda *a, **k: {"http": 401})
    res = {r["provider"]: r["status"] for r in ec.verify_live({"OPENAI_API_KEY": SECRET}, ["openai"])}
    assert res == {"openai": "auth_failure"}


def test_cli_env_check_exit_codes_and_no_secret_output(tmp_path, capsys):
    good = _write(tmp_path, f"OPENAI_API_KEY={SECRET}\n")
    assert models_cli.main(["env", "check", "--env-file", good, "--json"]) == models_cli.EXIT_OK
    assert SECRET not in capsys.readouterr().out
    bad = _write(tmp_path, f"OPENAI_API_KEY={SECRET}\nSUPABASE_ACCCESS_TOKEN=x\n")
    assert models_cli.main(["env", "check", "--env-file", bad, "--json"]) == models_cli.EXIT_UNAVAILABLE
    assert models_cli.main(["env", "check", "--env-file", str(tmp_path / "nope")]) == models_cli.EXIT_UNAVAILABLE
