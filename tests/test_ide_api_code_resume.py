"""IDE API 1.9.0: resume a governed /code run and approve its staged writes from the browser.

Same runner, same signed grant as ``python -m osiris_cli.code_task --resume``; the browser must
echo the payload digest it was shown. Models are scripted; nothing reaches Ollama.
"""

import http.client
import json
import shutil
import subprocess
import sys
import threading

import pytest

jsonschema = pytest.importorskip("jsonschema")

from osiris_cli import code_task, ide_api  # noqa: E402
from osiris_cli.code_runs import RunStore  # noqa: E402
from osiris_cli.code_task import run_task  # noqa: E402

CONTRACT = json.load(open(ide_api.CONTRACT_PATH))
BUGGY = "def add(a, b):\n    return a - b\n"
FIXED = "def add(a, b):\n    return a + b\n"
ACCEPT = f"{sys.executable} -m pytest -q -p no:cacheprovider test_calc.py"


def call(name, **args):
    return {"content": "", "tool_calls": [{"function": {"name": name, "arguments": args}}]}


def scripted(*steps):
    script = list(steps) + [{"content": "done"}]
    return lambda m, t, model: script.pop(0) if script else {"content": "done"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".osiris" / "code").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("OSIRIS_TEXT_TOOL_CALLS", raising=False)
    repo = home / "repo"
    repo.mkdir()
    (repo / "calc.py").write_text(BUGGY)
    (repo / "test_calc.py").write_text("from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    runs = home / ".osiris" / "code" / "runs"
    receipts = home / ".osiris" / "code" / "receipts.jsonl"
    store = RunStore(str(runs))
    from osiris_cli.pqc_enclave import setup_local_keys
    setup_local_keys(str(runs / "_enclave"), confirm=lambda prompt: True)

    def make(*steps, **kw):
        kw.setdefault("accept", ACCEPT)
        kw.setdefault("stop_after", "AWAITING_APPROVAL")
        return run_task("fix add in calc.py", root=str(repo), chat=scripted(*steps), out=lambda s: None,
                        store=store, receipts=str(receipts), confirm=lambda p: False, **kw)

    backend = ide_api.Backend(gateway_factory=lambda: None, slice_receipts=str(tmp_path / "slice.jsonl"),
                              examples_dir="", code_runs_dir=str(runs), code_receipts=str(receipts))
    return {"backend": backend, "make": make, "repo": repo, "runs": runs, "store": store, "home": home}


def check(route, payload):
    jsonschema.validate(payload, CONTRACT["routes"][route]["response"])


def write_fix():
    return call("write_file", path="calc.py", content=FIXED)


def snapshot(env, run_id):
    return (env["runs"] / f"{run_id}.json").read_bytes()


def api_error(fn, body):
    with pytest.raises(ide_api.ApiError) as e:
        fn(body)
    return e.value


def test_detail_shows_the_digest_to_approve(env):
    s = env["make"](write_fix())
    d = env["backend"].code_run({"run_id": s["run_id"]})
    check("POST /api/v1/code/run", d)
    a = d["approval"]
    assert d["resumable"] is True and a["required"] is True and a["files"] == ["calc.py"]
    run = env["store"].load(s["run_id"])
    expected = code_task.proposals_grant_spec(run["root"], run["proposals"], accept=run["accept"])[0]
    assert a["payload_sha256"] == expected
    assert str(env["home"]) not in json.dumps(a)


def test_plain_resume_never_answers_a_pending_approval(env):
    s = env["make"](write_fix())
    before = snapshot(env, s["run_id"])
    e = api_error(env["backend"].code_run_resume, {"run_id": s["run_id"]})
    assert e.status == 409 and e.kind == "APPROVAL_REQUIRED"
    assert snapshot(env, s["run_id"]) == before  # not even a RESUMED event
    assert (env["repo"] / "calc.py").read_text() == BUGGY


def test_approve_with_a_stale_or_wrong_digest_changes_nothing(env):
    s = env["make"](write_fix())
    before = snapshot(env, s["run_id"])
    e = api_error(env["backend"].code_run_approve, {"run_id": s["run_id"], "payload_sha256": "0" * 64})
    assert e.status == 409 and e.kind == "APPROVAL_DIGEST_MISMATCH"
    assert snapshot(env, s["run_id"]) == before
    assert (env["repo"] / "calc.py").read_text() == BUGGY


def test_approve_signs_applies_and_verifies(env):
    s = env["make"](write_fix())
    digest = env["backend"].code_run({"run_id": s["run_id"]})["approval"]["payload_sha256"]
    out = env["backend"].code_run_approve({"run_id": s["run_id"], "payload_sha256": digest})
    check("POST /api/v1/code/run/approve", out)
    assert out["state"] == "SUCCEEDED" and out["disposition"] == "VERIFIED"
    assert out["resumable"] is False and out["approval"]["required"] is False
    assert (env["repo"] / "calc.py").read_text() == FIXED
    run = env["store"].load(s["run_id"])
    grant = run["approval_grant"]
    assert grant["payload_sha256"] == digest and grant["approval_mode"] == "interactive"
    assert out["grant_id"] == grant["grant_id"]
    resumed = [h for h in run["history"] if h.get("event") == "RESUMED"]
    assert len(resumed) == 1 and "via ide-api" in resumed[0]["reason"] and digest[:16] in resumed[0]["reason"]
    assert out["receipts"]["chain_valid"] is True
    assert [r["kind"] for r in out["receipts"]["rows"]][-2:] == ["code.agent.apply_write", "code.agent.verify"]
    # A second approval of the same run is refused: it is terminal now.
    e = api_error(env["backend"].code_run_approve, {"run_id": s["run_id"], "payload_sha256": digest})
    assert e.status == 409 and e.kind == "RUN_NOT_RESUMABLE"


def test_approve_never_creates_a_signing_key(env):
    s = env["make"](write_fix())
    digest = env["backend"].code_run({"run_id": s["run_id"]})["approval"]["payload_sha256"]
    shutil.rmtree(env["runs"] / "_enclave")
    before = snapshot(env, s["run_id"])
    e = api_error(env["backend"].code_run_approve, {"run_id": s["run_id"], "payload_sha256": digest})
    assert e.status == 409 and e.kind == "SIGNING_KEY_REQUIRED" and str(env["home"]) not in e.message
    assert not (env["runs"] / "_enclave").exists()
    assert snapshot(env, s["run_id"]) == before
    assert (env["repo"] / "calc.py").read_text() == BUGGY


class Crash(BaseException):
    pass


def test_resume_after_a_crash_past_approval_needs_no_new_approval(env, monkeypatch):
    s = env["make"](write_fix())
    digest = env["backend"].code_run({"run_id": s["run_id"]})["approval"]["payload_sha256"]
    real_apply = code_task.apply_idempotent

    def crash(*a, **k):
        raise Crash()
    monkeypatch.setattr(code_task, "apply_idempotent", crash)
    with pytest.raises(Crash):
        env["backend"].code_run_approve({"run_id": s["run_id"], "payload_sha256": digest})
    run = env["store"].load(s["run_id"])
    assert run["state"] == "AWAITING_APPROVAL" and isinstance(run["approval_grant"], dict)
    grant_id = run["approval_grant"]["grant_id"]
    assert env["backend"].code_run({"run_id": s["run_id"]})["approval"]["required"] is False
    # The approval is already signed and stored, so a further approval is refused ...
    e = api_error(env["backend"].code_run_approve, {"run_id": s["run_id"], "payload_sha256": digest})
    assert e.status == 409 and e.kind == "NOTHING_TO_APPROVE"
    # ... and a plain resume finishes the run with that same grant.
    monkeypatch.setattr(code_task, "apply_idempotent", real_apply)
    out = env["backend"].code_run_resume({"run_id": s["run_id"]})
    check("POST /api/v1/code/run/resume", out)
    assert out["state"] == "SUCCEEDED" and out["grant_id"] == grant_id
    assert (env["repo"] / "calc.py").read_text() == FIXED


def test_resume_of_an_interrupted_tool_loop_fails_closed_like_the_cli(env):
    s = env["make"](write_fix(), stop_after="RUNNING")
    e = api_error(env["backend"].code_run_approve, {"run_id": s["run_id"], "payload_sha256": "a" * 64})
    assert e.status == 409 and e.kind == "NOTHING_TO_APPROVE"
    out = env["backend"].code_run_resume({"run_id": s["run_id"]})
    assert out["state"] == "FAILED" and "nothing was written" in out["history"][-1]["reason"]
    assert (env["repo"] / "calc.py").read_text() == BUGGY


def test_a_run_held_by_another_process_is_refused(env):
    s = env["make"](write_fix())
    with env["store"].locked(s["run_id"]):
        e = api_error(env["backend"].code_run_resume, {"run_id": s["run_id"]})
    assert e.status == 409 and e.kind == "RUN_NOT_RESUMABLE" and "another process" in e.message


@pytest.mark.parametrize("body,status,kind", [
    ({"run_id": "../../etc/passwd"}, 400, "BAD_RUN_ID"),
    ({"run_id": None}, 400, "BAD_RUN_ID"),
    ({"run_id": "code-000000000000"}, 404, "NO_RUN"),
])
def test_bad_or_unknown_run_ids(env, body, status, kind):
    for fn in (env["backend"].code_run_resume, env["backend"].code_run_approve):
        e = api_error(fn, {**body, "payload_sha256": "0" * 64})
        assert (e.status, e.kind) == (status, kind)


@pytest.mark.parametrize("digest", [None, "", "ABC", "0" * 63, "G" * 64, 7])
def test_approve_requires_a_well_formed_digest(env, digest):
    s = env["make"](write_fix())
    e = api_error(env["backend"].code_run_approve, {"run_id": s["run_id"], "payload_sha256": digest})
    assert (e.status, e.kind) == (400, "BAD_DIGEST")


@pytest.mark.parametrize("addr,ok", [
    (("127.0.0.1", 1), True), (("127.8.9.1", 1), True), (("::1", 1, 0, 0), True),
    (("::ffff:127.0.0.1", 1, 0, 0), True), (("192.168.1.10", 1), False), (("10.0.0.2", 1), False),
    (("::ffff:192.168.1.10", 1, 0, 0), False), (("not-an-ip", 1), False), ((), False),
])
def test_loopback_peer_check(addr, ok):
    assert ide_api._is_loopback_peer(addr) is ok


def test_routes_are_served_over_http_with_token_and_loopback_peer(env, monkeypatch):
    httpd, token = ide_api.serve(env["backend"], port=0)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        port = httpd.server_address[1]
        s = env["make"](write_fix())

        def req(path, body, tok=True):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
            h = {"Host": f"127.0.0.1:{port}", "Content-Type": "application/json"}
            if tok:
                h["X-OSIRIS-Token"] = token
            c.request("POST", path, body=json.dumps(body).encode(), headers=h)
            r = c.getresponse()
            out = json.loads(r.read())
            c.close()
            return r.status, out

        assert req("/api/v1/code/run/resume", {"run_id": s["run_id"]}, tok=False)[0] == 401
        st, out = req("/api/v1/code/run/resume", {"run_id": s["run_id"]})
        assert st == 409 and out["error"]["kind"] == "APPROVAL_REQUIRED"
        jsonschema.validate(out, CONTRACT["error"])
        st, detail = req("/api/v1/code/run", {"run_id": s["run_id"]})
        digest = detail["approval"]["payload_sha256"]

        # A non-loopback peer is refused before the body is read, even with the token.
        real_check = ide_api._is_loopback_peer
        monkeypatch.setattr(ide_api, "_is_loopback_peer", lambda addr: False)
        st, out = req("/api/v1/code/run/approve", {"run_id": s["run_id"], "payload_sha256": digest})
        assert st == 403 and out["error"]["kind"] == "LOOPBACK_ONLY"
        assert (env["repo"] / "calc.py").read_text() == BUGGY
        monkeypatch.setattr(ide_api, "_is_loopback_peer", real_check)

        st, out = req("/api/v1/code/run/approve", {"run_id": s["run_id"], "payload_sha256": digest})
        assert st == 200 and out["api_version"] == ide_api.API_VERSION and out["state"] == "SUCCEEDED"
        assert (env["repo"] / "calc.py").read_text() == FIXED
        assert token not in json.dumps(out) and str(env["home"]) not in json.dumps(out)
    finally:
        httpd.shutdown()
        httpd.server_close()
