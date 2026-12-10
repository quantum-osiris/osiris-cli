"""P0-03: the proposal firewall rejects placeholder and destructive candidates before /apply.

The adversarial fixture is the destructive invariance.py proposal (see
tests/fixtures/p0_invariance/README.md: the candidate is a reconstruction, the original module
is byte-exact).
"""
import ast
import hashlib
import subprocess
from pathlib import Path

import pytest

import payload_gate
from osiris_cli import code_agent, proposal_firewall
from osiris_cli.code_agent import CodeAgent, Denied
from osiris_cli.proposal_firewall import assess

FIXTURES = Path(__file__).parent / "fixtures" / "p0_invariance"
ORIGINAL = (FIXTURES / "invariance_original.py.txt").read_bytes()
PROPOSAL = (FIXTURES / "invariance_placeholder_proposal.py.txt").read_text(encoding="utf-8")


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def codes(verdict):
    return {f.code for f in verdict.findings}


def git(root, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                   cwd=root, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "dnalang-core"
    (root / "dnalang").mkdir(parents=True)
    (root / "dnalang" / "invariance.py").write_bytes(ORIGINAL)
    git(root, "init", "-q")
    git(root, "add", ".")
    git(root, "commit", "-qm", "base")
    return root


def call(name, **args):
    return {"content": "", "tool_calls": [{"function": {"name": name, "arguments": args}}]}


def scripted(*turns):
    it = iter(list(turns) + [{"content": "done"}])
    return lambda messages, tools, model: next(it)


# ── the fixture itself ─────────────────────────────────────────────────────────

def test_fixture_is_the_recorded_module_and_a_43_line_candidate():
    assert sha(ORIGINAL) == "0bbf415633f3756ddd9a8c4aae561d7ed3baa734e7f704fc3d3a5272499236e3"
    assert len(ORIGINAL.decode().splitlines()) == 230
    assert len(PROPOSAL.splitlines()) == 43


def test_ast_validity_alone_would_have_accepted_the_candidate():
    ast.parse(PROPOSAL)  # parses: AST validity is not semantic correctness


def test_the_existing_placeholder_gate_rejects_it_but_was_not_on_the_code_path():
    assert payload_gate.check_payload(PROPOSAL) is not None


def test_firewall_rejects_the_destructive_invariance_replacement_even_after_a_read():
    v = assess("dnalang/invariance.py", ORIGINAL, PROPOSAL, read_sha256=sha(ORIGINAL))
    assert not v.ok
    assert {"PLACEHOLDER_TEXT", "STUB_FUNCTION", "EMPTY_CLASS", "API_REMOVED",
            "DESTRUCTIVE_REPLACEMENT"} <= codes(v)
    detail = {f.code: f.detail for f in v.findings}
    assert "_distribution" in detail["STUB_FUNCTION"] and "_verdict" in detail["STUB_FUNCTION"]
    assert "Finding" in detail["EMPTY_CLASS"] and "Audit" in detail["EMPTY_CLASS"]
    assert "SCREEN_POINTS" in detail["API_REMOVED"] and "Audit.invariant" in detail["API_REMOVED"]
    assert "_exact" in v.risk["removed_definitions"] and v.risk["shrink"] >= 0.5
    rec = v.record()
    assert rec["after_sha256"] == sha(PROPOSAL.encode()) and rec["semantic_check"] is False


def test_unread_blind_replacement_is_also_an_unseen_deletion():
    v = assess("dnalang/invariance.py", ORIGINAL, PROPOSAL)
    assert "UNSEEN_DELETION" in codes(v)


def test_code_agent_never_stages_or_shows_the_candidate(repo):
    shown = []
    agent = CodeAgent(root=str(repo), out=lambda s: None,
                      chat=scripted(call("read_file", path="dnalang/invariance.py"),
                                    call("write_file", path="dnalang/invariance.py", content=PROPOSAL)),
                      propose_write=lambda p, c: shown.append(p) or True, has_pending_write=lambda: False)
    result = agent.run("simplify the invariance audit")
    assert shown == [] and agent._pending_proposals == {} and not agent._wrote
    denied = [d for d in result.decisions if d["tool"] == "write_file"]
    assert denied[0]["decision"] == "DENIED" and "proposal rejected before it reached /apply" in denied[0]["reason"]
    assert agent.firewall_rejections and not agent.firewall_rejections[0]["ok"]
    assert (repo / "dnalang" / "invariance.py").read_bytes() == ORIGINAL
    with pytest.raises(Denied, match="no pending write proposal"):
        agent.apply_pending_write(approve=lambda prop: True)


# ── screens one at a time ─────────────────────────────────────────────────────

BASE = '''"""m."""
LIMIT = 3


def add(a, b, *, scale=1):
    return (a + b) * scale


class Box:
    def size(self):
        return LIMIT + 1
'''


def test_an_honest_edit_passes_and_says_it_is_not_a_semantic_check():
    new = BASE.replace("return (a + b) * scale", "return scale * (a + b)")
    v = assess("m.py", BASE.encode(), new, read_sha256=sha(BASE.encode()))
    assert v.ok, v.summary()
    assert "not a semantic check" in v.summary()


def test_adding_an_optional_parameter_is_compatible():
    new = BASE.replace("*, scale=1)", "*, scale=1, offset=0)").replace("* scale\n", "* scale + offset\n")
    assert assess("m.py", BASE.encode(), new, read_sha256=sha(BASE.encode())).ok


@pytest.mark.parametrize("new, code", [
    (BASE.replace("LIMIT = 3\n", ""), "API_REMOVED"),
    (BASE.replace("    def size(self):\n        return LIMIT + 1\n", "    x = 1\n"), "API_REMOVED"),
    (BASE.replace("def add(a, b, *, scale=1)", "def add(a, *, scale=1)").replace("(a + b)", "(a + a)"),
     "API_SIGNATURE_CHANGED"),
    (BASE.replace("def add(a, b, *, scale=1)", "def add(a, b, c, *, scale=1)"), "API_SIGNATURE_CHANGED"),
    (BASE.replace("return (a + b) * scale", "pass"), "STUB_FUNCTION"),
    (BASE.replace("return (a + b) * scale", "raise NotImplementedError"), "STUB_FUNCTION"),
    (BASE + "\n\ndef helper(x):\n    ...\n", "STUB_FUNCTION"),
    (BASE + "\n\nclass Later:\n    pass\n", "EMPTY_CLASS"),
    (BASE.replace("return (a + b) * scale", "return (a + b) * scale  # rest of the code omitted for brevity"),
     "PLACEHOLDER_TEXT"),
    (BASE.replace("return (a + b) * scale", "return (a + b) * scale\n    # TODO: implement rounding"),
     "PLACEHOLDER_TEXT"),
    ("def add(a, b)\n    return a\n", "SYNTAX_ERROR"),
    ("", "EMPTIED_FILE"),
])
def test_each_screen(new, code):
    v = assess("m.py", BASE.encode(), new, read_sha256=sha(BASE.encode()))
    assert code in codes(v), v.summary()


def test_legitimate_empty_bodies_are_not_placeholders():
    new = BASE + '''

class Halt(Exception):
    pass


class Sink(Protocol):
    def write(self, data): ...


class Base(ABC):
    @abstractmethod
    def run(self):
        raise NotImplementedError
'''
    assert assess("m.py", BASE.encode(), new, read_sha256=sha(BASE.encode())).ok


def test_a_preexisting_stub_is_not_blamed_on_the_candidate():
    base = BASE + "\n\ndef hook(event):\n    pass\n"
    new = base.replace("return LIMIT + 1", "return LIMIT + 2")
    assert assess("m.py", base.encode(), new, read_sha256=sha(base.encode())).ok


def test_a_test_that_cannot_fail_is_rejected_and_real_tests_pass():
    silent = "def test_add():\n    add(1, 2)\n"
    assert "TEST_WITHOUT_ASSERTION" in codes(assess("tests/test_m.py", None, silent))
    real = ("import pytest\n\n\ndef test_add():\n    assert add(1, 2) == 3\n\n\n"
            "def test_bad():\n    with pytest.raises(TypeError):\n        add(1)\n")
    assert assess("tests/test_m.py", None, real).ok


def test_source_changed_since_read_and_unseen_deletion():
    stale = BASE.replace("LIMIT = 3", "LIMIT = 4")
    v = assess("m.py", stale.encode(), stale.replace("+ 1", "+ 2"), read_sha256=sha(BASE.encode()))
    assert "SOURCE_CHANGED_SINCE_READ" in codes(v)
    big = "".join(f"V{i} = {i}\n" for i in range(12))
    assert "UNSEEN_DELETION" in codes(assess("v.py", big.encode(), "V0 = 0\n"))
    # a precondition-bound patch is source-verified
    assert "UNSEEN_DELETION" not in codes(assess("v.py", big.encode(), "V0 = 0\n", source_verified=True))


def test_non_python_files_get_the_text_screens():
    assert "PLACEHOLDER_TEXT" in codes(assess("README.md", b"# T\n\nreal text\n",
                                              "# T\n\n... rest of the file remains unchanged\n",
                                              read_sha256=sha(b"# T\n\nreal text\n")))
    assert "EMPTIED_FILE" in codes(assess("notes.txt", b"keep\n", "", read_sha256=sha(b"keep\n")))
    assert assess("notes.txt", b"keep\n", "keep\nmore\n", read_sha256=sha(b"keep\n")).ok


# ── binding: the screened candidate is the applied candidate ─────────────────

def _staged(repo, content, read=True):
    turns = ([call("read_file", path="mod.py")] if read else []) + [call("write_file", path="mod.py", content=content)]
    agent = CodeAgent(root=str(repo), out=lambda s: None, chat=scripted(*turns),
                      propose_write=lambda p, c: True, has_pending_write=lambda: False)
    agent.run("edit mod")
    return agent


@pytest.fixture
def small_repo(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    (root / "mod.py").write_text(BASE)
    git(root, "init", "-q")
    git(root, "add", ".")
    git(root, "commit", "-qm", "base")
    return root


def test_staged_proposal_carries_candidate_digest_base_commit_and_verdict(small_repo):
    new = BASE.replace("+ 1", "+ 2")
    agent = _staged(small_repo, new)
    prop = agent._pending_proposals["mod.py"]
    assert prop["candidate_sha256"] == sha(new.encode()) == prop["after_sha256"]
    assert prop["base_commit"] == agent.workspace.base_commit and len(prop["base_commit"]) == 40
    assert prop["firewall"]["ok"] is True and prop["workspace_root"] == agent.root
    rec = agent.apply_pending_write(approve=lambda p: True)
    assert rec["decision"] == "GRANTED" and (small_repo / "mod.py").read_text() == new


def test_a_swapped_candidate_is_not_applied_even_with_a_consistent_digest(small_repo):
    agent = _staged(small_repo, BASE.replace("+ 1", "+ 2"))
    prop = agent._pending_proposal
    evil = BASE.replace("return LIMIT + 1", "pass")
    prop["content"], prop["after_sha256"] = evil, sha(evil.encode())
    with pytest.raises(Denied, match="not the candidate the proposal firewall screened"):
        agent.apply_pending_write(approve=lambda p: True)
    assert (small_repo / "mod.py").read_text() == BASE


def test_apply_refuses_after_head_moves(small_repo):
    agent = _staged(small_repo, BASE.replace("+ 1", "+ 2"))
    (small_repo / "other.txt").write_text("x\n")
    git(small_repo, "add", "other.txt")
    git(small_repo, "commit", "-qm", "moved")
    with pytest.raises(Denied, match="HEAD moved"):
        agent.apply_pending_write(approve=lambda p: True)
    assert (small_repo / "mod.py").read_text() == BASE


def test_write_patch_is_screened_too(small_repo):
    digest = sha((small_repo / "mod.py").read_bytes())
    agent = CodeAgent(root=str(small_repo), out=lambda s: None, propose_write=lambda p, c: True,
                      has_pending_write=lambda: False,
                      chat=scripted(call("write_patch", path="mod.py", expected_sha256=digest,
                                         old_string="return (a + b) * scale", new_string="pass")))
    result = agent.run("stub add")
    assert agent._pending_proposals == {}
    assert "STUB_FUNCTION" in [d for d in result.decisions if d["tool"] == "write_patch"][0]["reason"]


# ── the REPL console: /apply re-checks the binding ────────────────────────────

class _Allowed:
    allowed, reason = True, ""


class _Queue:
    def check_promotion_allowed(self, **_kw):
        return _Allowed()


@pytest.fixture
def console(tmp_path, monkeypatch):
    import osiris_termux_console as otc
    from osiris_cli import quarantine

    monkeypatch.setattr(otc, "APPLY_BLOCK_FILE", str(tmp_path / "APPLY_BLOCKED"))
    monkeypatch.setitem(otc._apply_blocked, "reason", None)
    monkeypatch.setattr(quarantine, "QuarantineQueue", _Queue)
    writes = []
    monkeypatch.setattr(otc, "_atomic_write_bytes", lambda path, data: writes.append(path))
    monkeypatch.setattr(otc, "_record_state_change", lambda *a, **k: pytest.fail("nothing may be recorded"))
    return otc, writes


def _console_pending(otc, monkeypatch, repo, content, **binding):
    target = str(repo / "mod.py")
    pending = {"path": target, "content": content, "existed": True, "raw_path": "mod.py", "story_meta": None,
               "base_sha256": sha((repo / "mod.py").read_bytes()),
               "candidate_digest": sha(content.encode()), "firewall": {"ok": True}, **binding}
    monkeypatch.setattr(otc, "_pending_write", pending)


def test_console_apply_refuses_content_that_is_not_the_screened_candidate(console, monkeypatch, small_repo, capsys):
    otc, writes = console
    _console_pending(otc, monkeypatch, small_repo, BASE.replace("+ 1", "+ 2"))
    otc._pending_write["content"] = "LIMIT = 0\n"  # swapped after screening
    otc._apply_pending_write()
    assert writes == [] and "not the candidate the proposal firewall screened" in capsys.readouterr().out


def test_console_apply_refuses_when_head_moved(console, monkeypatch, small_repo, capsys):
    otc, writes = console
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=small_repo, capture_output=True, text=True,
                          check=True).stdout.strip()
    _console_pending(otc, monkeypatch, small_repo, BASE.replace("+ 1", "+ 2"),
                     base_commit=head, workspace_root=str(small_repo))
    (small_repo / "other.txt").write_text("x\n")
    git(small_repo, "add", "other.txt")
    git(small_repo, "commit", "-qm", "moved")
    otc._apply_pending_write()
    assert writes == [] and "HEAD moved" in capsys.readouterr().out


def test_otc_bind_pending_binds_only_the_matching_content(monkeypatch):
    import osiris_termux_console as otc

    monkeypatch.setattr(otc, "_pending_write", {"path": "/x", "content": "other"})
    code_agent._otc_bind_pending({"content": "mine", "candidate_sha256": "a" * 64, "base_commit": "b" * 40,
                                  "workspace_root": "/w", "firewall": {"ok": True}})
    assert "candidate_digest" not in otc._pending_write
    monkeypatch.setattr(otc, "_pending_write", {"path": "/x", "content": "mine"})
    code_agent._otc_bind_pending({"content": "mine", "candidate_sha256": "a" * 64, "base_commit": "b" * 40,
                                  "workspace_root": "/w", "firewall": {"ok": True}})
    assert otc._pending_write["candidate_digest"] == "a" * 64 and otc._pending_write["base_commit"] == "b" * 40


def test_module_names_its_limits():
    assert proposal_firewall.SHRINK_LIMIT == 0.5 and proposal_firewall.UNSEEN_DELETION_LINES == 5
