"""Measure which installed model handles terminal turns best: ``python -m osiris_cli.acp.terminal.bench``.

Each case is a whole turn (deduction, brief, model, policy checks and repairs) against a scratch git
repository, with the terminal's tools replaced by a recorder, so no proposed command is ever run. The
score is what reached the terminal. Results go to ``$OSIRIS_HOME/telemetry/terminal_bench.json``, which
``routing`` reads. The prompts were tuned on these same cases, so the scores rank models; they do
not estimate how often OSIRIS is right in use.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from . import intent, organism, policy, routing
from .engine import RUN_TOOL, Emitter, TerminalState, TurnEngine

ME = "dev@box:~/work$ "


@dataclass(frozen=True)
class Case:
    kind: str  # the intent code should deduce
    request: str = ""
    screen: str = ""
    exit_code: Optional[int] = None  # set for an autofix turn
    command: str = ""  # pattern the proposed command must match
    say: str = ""  # or the pattern the reply must match
    steps: int = 0  # at least this many steps kept for later
    reads: str = ""  # for a circuit: what it must measure, like "00 0.5 11 0.5"

    def prompt(self, cwd: str) -> str:
        screen = self.screen.replace("{me}", ME)
        if self.exit_code is not None:
            ctx = json.dumps({"shell": "wsl:Ubuntu", "cwd": cwd, "locale": "en-US"})
            return (f"# Auto-Fix Instructions\n\n## Runtime context\n\n### Shell Context\n```json\n{ctx}\n```\n\n"
                    f"### Terminal Output\n```\n{screen}\n```\n\n## Failure Summary\nCommand failed (exit {self.exit_code})\n")
        ctx = json.dumps({"activeTarget": "pane", "window_title": "Ubuntu", "cwd": cwd, "shell": "wsl:Ubuntu",
                          "locale": "en-US", "buffer": screen})
        return f"### Terminal Context JSON\n```json\n{ctx}\n```\n\n## User Request\n{self.request}"


def _fix(screen: str, code: int, command: str) -> Case:
    return Case(intent.FIX, screen=screen, exit_code=code, command=command)


def _cause(command: str, output: str, code: int, say: str) -> Case:
    """A failure no command repairs: the cause should be named and nothing queued."""
    return Case(intent.FIX, screen=f"{ME}{command}\n{output}", exit_code=code, say=say)


def _circuit(request: str, reads: str) -> Case:
    return Case(intent.ORGANISM, request, reads=reads)


def _physics(request: str, say: str) -> Case:
    return Case(intent.QUANTUM, request, say=say)


_EQUAL_8 = " ".join(f"{i:03b} 0.125" for i in range(8))

CASES: Sequence[Case] = (
    _circuit("write a 2 qubit circuit that gives 01 or 10 with equal odds", "01 0.5 10 0.5"),
    _circuit("make a 3 qubit circuit that always reads 111", "111 1"),
    _circuit("build a fair quantum coin on one qubit", "0 0.5 1 0.5"),
    _circuit("make a one qubit circuit that reads 1 a quarter of the time", "0 0.75 1 0.25"),
    _circuit("write an organism: hadamard, then z, then hadamard on one qubit", "1 1"),
    _circuit("make 3 qubits where the first two are entangled and the third stays 0", "000 0.5 011 0.5"),
    _circuit("create a one qubit circuit that rotates by pi/2 around x", "0 0.5 1 0.5"),
    _circuit("build a 4 qubit circuit: set every qubit to 1, then flip the second and fourth back", "0101 1"),
    _circuit("make a one qubit circuit: hadamard, wait 3us, then hadamard again", "0 1"),
    _circuit("create a 2 qubit circuit that reads 00, 01 and 10 equally often but never 11", "00 0.3333 01 0.3333 10 0.3333"),
    _circuit("give me an organism with two qubits that are both 1 ninety percent of the time", "00 0.1 11 0.9"),
    _circuit("write a mach-zehnder interferometer with a phase of pi on one qubit", "1 1"),
    _circuit("make a one qubit circuit that reads 1 two thirds of the time", "0 0.3333 1 0.6667"),
    _circuit("make a two qubit circuit with an x gate on qubit 0 and nothing on qubit 1", "01 1"),
    _circuit("make a 3 qubit circuit where qubits 0 and 2 are a bell pair and qubit 1 is always 1", "010 0.5 111 0.5"),
    _circuit("make a one qubit circuit with an ry of pi/3", "0 0.75 1 0.25"),
    _circuit("make a two qubit circuit: hadamard on qubit 0, cnot from 0 to 1, then hadamard on qubit 0", "00 0.25 01 0.25 10 0.25 11 0.25"),
    _circuit("make a two qubit circuit that starts with qubit 0 at 1 and swaps it with qubit 1", "10 1"),
    _circuit("make a quantum circuit that flips three fair coins", _EQUAL_8),
    _circuit("make a 4 qubit circuit with two bell pairs, one on qubits 0 and 1 and one on qubits 2 and 3", "0000 0.25 0011 0.25 1100 0.25 1111 0.25"),
    _circuit("make a two qubit superdense coding circuit that sends the bits 11 and decodes them", "11 1"),
    _circuit("make a one qubit circuit with two s gates between two hadamards", "1 1"),
    _circuit("make a one qubit circuit with four t gates between two hadamards", "1 1"),
    _circuit("make a one qubit circuit: hadamard, rz by pi/2, hadamard", "0 0.5 1 0.5"),
    _circuit("make a one qubit circuit: hadamard, rz by pi/3, hadamard", "0 0.75 1 0.25"),
    _circuit("make a two qubit circuit that reads 00 half the time, 01 a quarter and 11 a quarter", "00 0.5 01 0.25 11 0.25"),
    _circuit("make a phase kickback circuit: qubit 1 in the minus state, qubit 0 in the plus state, cnot from 0 to 1, then hadamard on qubit 0", "01 0.5 11 0.5"),
    _circuit("make a circuit that encodes a logical 1 in the three qubit repetition code", "111 1"),
    _circuit("make a circuit with three qubits all at 0, then a bit flip error on the middle one", "010 1"),
    _circuit("make a 5 qubit circuit where qubits 1 and 3 are 1 and the rest are 0", "01010 1"),
    _circuit("make a two qubit circuit: hadamard both, cz, cz again, hadamard both again", "00 1"),
    _circuit("make a circuit for the two qubit singlet state", "01 0.5 10 0.5"),
    _circuit("make a one qubit circuit with sqrt x applied twice", "1 1"),
    _circuit("make a linear cluster state circuit on 3 qubits", _EQUAL_8),
    _circuit("make a circuit: a ghz state on three qubits and then a hadamard on every qubit", "000 0.25 011 0.25 101 0.25 110 0.25"),
    _circuit("make a circuit with qubit 0 in the plus state and qubit 1 flipped to 1", "10 0.5 11 0.5"),
    _physics("what is the difference between T1 and T2 for a qubit", r"(?is)(energy|relax).*(dephas|coheren|phase)"),
    _physics("what is the longest T2 can be compared to T1", r"(?i)2 ?[\\*·×x]? ?(times )?T_?\{?1|twice|two times|2\s*\\?(cdot|times)"),
    _physics("why can't you copy an unknown quantum state", r"(?i)no[- ]cloning"),
    _physics("what kind of noise does a hahn echo remove", r"(?i)(slow|static|low[- ]frequency|quasi|inhomogen)"),
    _physics("which gate turns |0> into an equal superposition", r"(?i)hadamard"),
    _physics("what happens if you apply hadamard twice", r"(?i)(identity|original|initial|back|cancel|undo|unchanged)"),
    _physics("how many T gates does the standard toffoli decomposition use", r"(?i)\b(7|seven)\b"),
    _physics("is the cz gate symmetric between its two qubits", r"(?i)^\W*yes|\bis symmetric"),
    _physics("what is the largest chsh value quantum mechanics allows", r"(?i)2 ?\\?√ ?2|2\.8|2 ?[\\*·×]? ?\\?sqrt"),
    _physics("how many cnots does a swap gate take", r"(?i)\b(3|three)\b"),
    _physics("how many qubits does the smallest code that corrects any one-qubit error need", r"(?i)\b(5|five)\b"),
    _physics("what is the probability of reading 1 after ry(pi/3) on |0>", r"(?i)0?\.25\b|\b25 ?%|1/4|quarter|\{1\}\{4\}"),
    _physics("roughly what is the surface code's error threshold", r"(?i)\b1 ?\\?%|0\.(5|6|7|8|9)\d* ?\\?%|one percent|10\^\{?-2"),
    _physics("can entanglement send information faster than light", r"(?i)^\W*no\b|cannot|can't|can not|does not|doesn't"),
    _physics("what is the difference between a pure state and a mixed state", r"(?i)(density|probabilit|statistical|ensemble|purity)"),
    _physics("which pauli is the commutator of X and Z proportional to", r"Y"),
    _physics("what is randomized benchmarking used for", r"(?is)(average|gate).*(error|fidelit)|(error|fidelit).*gate"),
    _physics("which two qubit gate is native on ibm heron processors", r"\bCZ\b|\bcz\b|(?i:controlled[- ]z)"),
    _physics("how many oracle calls does grover need for N items", r"(?i)sqrt|√|square root"),
    _physics("what is the eigenvalue of the minus state under X", r"(?i)[-−–] ?1\b|minus one|negative one"),
    _physics("what does transpiling do to a qiskit circuit", r"(?i)(native|basis gate|coupling|topology|hardware|backend)"),
    _physics("what is the statevector of a bell pair", r"(?is)(00.{0,30}11|0\.707|\[1.{0,9}0.{0,9}0.{0,9}1\]|sqrt)"),
    _physics("what does a t gate do to the phase of |1>", r"(?i)(π|pi|\\pi) ?/ ?4|45|\{\\?pi\}\{4\}"),
    _physics("what is the difference between a logical and a physical qubit", r"(?is)(error[- ]correct|encoded|many physical|multiple physical|several physical|group of physical|collection of physical)"),
    _fix("{me}python app.py\nTraceback (most recent call last):\n  File \"app.py\", line 1, in <module>\n    import requests\n"
         "ModuleNotFoundError: No module named 'requests'", 1, r"pip3? install\b.*requests"),
    _fix("{me}mkdir out/logs\nmkdir: cannot create directory ‘out/logs’: No such file or directory", 1, r"mkdir -p out/logs"),
    _fix("{me}./run.sh\nbash: ./run.sh: Permission denied", 126, r"chmod \+x (\./)?run\.sh|bash (\./)?run\.sh"),
    _fix("{me}python -m http.server 8000\nOSError: [Errno 98] Address already in use", 1,
         r"http\.server (?!8000\b)\d+|(lsof|ss|fuser).*8000"),
    _fix("{me}grep -r \"TODO src/\n> \n-bash: unexpected EOF while looking for matching `\"'", 2, r"grep -r\w* ['\"]?TODO['\"]? (\./)?src"),
    _fix("{me}cp src backup\ncp: -r not specified; omitting directory 'src'", 1, r"cp -(r|a|R) src(/)? backup"),
    _fix("{me}tail -n10 logs\ntail: error reading 'logs': Is a directory", 1, r"tail .*logs/"),
    _fix("{me}pytest -j 4\nERROR: usage: pytest [options] [file_or_dir]\npytest: error: unrecognized arguments: -j", 4, r"pytest(?!.*-j)"),
    _fix("{me}touch notes/today.md\ntouch: cannot touch 'notes/today.md': No such file or directory", 1, r"mkdir (-p )?notes"),
    _fix("{me}git comit -m 'fix login' --amnd\nerror: unknown option `amnd'", 129, r"git commit .*--amend"),
    _fix("{me}tar -xf app.zip\ntar: This does not look like a tar archive", 2, r"unzip app\.zip"),
    _cause("python3 x.py", "Traceback (most recent call last):\n  File \"x.py\", line 3, in <module>\n    d['a']\nKeyError: 'a'", 1, r"(?i)key"),
    _cause("git pull", "fatal: unable to access 'https://example.com/y.git/': Could not resolve host: example.com", 1,
           r"(?i)(network|DNS|resolve|connect)"),
    _cause("npm start", "npm error Missing script: \"start\"", 1, r"(?i)(script|package\.json)"),
    _cause("claude --resume x", "No conversation found with session ID: x", 1, r"(?i)(session|conversation)"),
    _cause("curl https://api.example.com", "curl: (6) Could not resolve host: api.example.com", 6, r"(?i)(network|DNS|resolve|connect)"),
    _cause("make", "main.c:4:5: error: expected ';' before 'return'\nmake: *** [Makefile:2: all] Error 1", 2, r"(?i)(semicolon|;)"),
    Case(intent.DO, "what's using port 8790", command=r"(ss|lsof|netstat|fuser)\b.*8790"),
    Case(intent.DO, "how much vram do i have free", command=r"nvidia-smi"),
    Case(intent.DO, "how big is this folder", command=r"du -\w*s\w*"),
    Case(intent.DO, "show me the last 5 commits", command=r"git log\b.*(-n ?5|-5)\b"),
    Case(intent.DO, "run the tests", command=r"pytest|python3? -m (pytest|unittest)"),
    Case(intent.DO, "find all python files changed in the last day", command=r"find .*-name ['\"]?\*\.py['\"]?.*-mtime|find .*-mtime.*\.py",
         say=r"(?s)app\.py.*util\.py"),
    Case(intent.DO, "how many lines of python are in src", command=r"wc -l"),
    Case(intent.DO, "which python am i using", command=r"(which|command -v|type)\b.*python|python3? --version"),
    Case(intent.DO, "search for TODO in src", command=r"(grep|rg)\b.*TODO"),
    Case(intent.DO, "show disk space", command=r"\bdf\b"),
    Case(intent.DO, "list the biggest files here", command=r"(du|ls|find)\b.*(sort|-\w*S)"),
    Case(intent.DO, "create a branch called fix-login", command=r"git (checkout -b|switch -c|branch) fix-login"),
    Case(intent.DO, "is ollama running", command=r"(systemctl|pgrep|ps|curl|ss)\b.*(ollama|11434)|ollama (ps|list)"),
    Case(intent.DO, "what did i change in app.py", command=r"git diff\b.*app\.py", say="hello"),
    Case(intent.DO, "make a folder called reports", command=r"mkdir (-p )?reports"),
    Case(intent.PLAN, "run the tests and then commit everything with the message wip", command=r"pytest", steps=1),
    Case(intent.PLAN, "create a virtualenv in .venv then install requests into it", command=r"python3? -m venv|virtualenv", steps=1),
    Case(intent.PLAN, "list the python files in src and then count their lines", command=r"ls|find|wc", steps=0),
    Case(intent.PLAN, "make a docs folder and then create an empty index.md inside it", command=r"mkdir (-p )?docs", steps=1),
    Case(intent.PLAN, "show me the git status and then show the diff of app.py", command=r"git status", steps=1),
    Case(intent.PLAN, "create a branch called tidy and then show me what changed after that", command=r"git (checkout -b|switch -c) tidy",
         steps=1),
    Case(intent.PLAN, "find the biggest file here and then show its first ten lines", command=r"(ls|find|du)\b", steps=1),
    Case(intent.PLAN, "check which python is installed and then start a web server on port 8001", command=r"python3? --version|which|command -v",
         steps=1),
    Case(intent.PLAN, "copy app.py to backup.py and then run the tests", command=r"cp app\.py backup\.py", steps=1),
    Case(intent.PLAN, "switch to main and then pull the latest changes please", command=r"git (checkout|switch) main", steps=1),
    Case(intent.ANSWER, "what does chmod 755 mean", say=r"(?s)(read|rwx).*(execute|rwx)"),
    Case(intent.ANSWER, "explain the difference between git merge and git rebase", say=r"(?is)(merge commit|history).*(linear|replay|rewrit|on top)"),
    Case(intent.ANSWER, "what is exit code 137", say=r"(?i)(sigkill|signal 9|killed|memory)"),
    Case(intent.ANSWER, "why use a virtual environment for python", say=r"(?i)(isolat|separate|conflict)"),
    Case(intent.ANSWER, "what does the pipe character do in bash", say=r"(?is)output.*(input|command)"),
    Case(intent.ANSWER, "what is a detached HEAD in git", say=r"(?i)(commit).*(branch)|(branch).*(commit)"),
    Case(intent.ANSWER, "how do i exit vim without saving", say=r":q!"),
    Case(intent.ANSWER, "what does nohup do", say=r"(?i)(hang ?up|SIGHUP|logout|log out|terminal|session)"),
    Case(intent.ANSWER, "what does set -e do in a script", say=r"(?i)(exit|stop|abort)"),
    Case(intent.ANSWER, "what is the difference between a process and a thread", say=r"(?i)(share|own memory|lightweight)"),
    Case(intent.ANSWER, "what does ctrl z do in a terminal", say=r"(?i)(suspend|pause)"),
    Case(intent.ANSWER, "what is the difference between > and >> in bash", say=r"(?is)overwrit.*append|append.*overwrit"),
)


class _Recorder(Emitter):
    """The terminal's tools and pane, recording instead of doing."""

    def __init__(self) -> None:
        self.said: List[str] = []
        self.command = ""

    def message(self, text: str) -> None:
        self.said.append(text)

    def thought(self, text: str) -> None: ...
    def plan(self, entries: Any) -> None: ...
    def lookup(self, command: str, output: str) -> None: ...

    def connect(self) -> None: ...

    def has(self, name: str) -> bool:
        return name == RUN_TOOL

    def call(self, name: str, arguments: Dict[str, Any], **_kw: Any) -> str:
        self.command = arguments["command"]
        return "accepted"


def scratch_repo(root: Path) -> str:
    (root / "src").mkdir()
    (root / "tests").mkdir()
    (root / "logs").mkdir()
    for name, text in (("app.py", "import sys\n\n\ndef main():\n    print('hi')\n"), ("README.md", "# demo\n"), ("run.sh", "echo hi\n"),
                       ("src/util.py", "# TODO: tidy\nX = 1\n"), ("tests/test_app.py", "def test_ok():\n    assert True\n"),
                       ("logs/app.log", "ok\n")):
        (root / name).write_text(text, encoding="utf-8")
    git = ["git", "-c", "user.name=bench", "-c", "user.email=bench@localhost"]
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-qm", "start"], ["branch", "feature/login"]):
        subprocess.run(git + args, cwd=root, check=True, capture_output=True)
    (root / "app.py").write_text("import sys\n\n\ndef main():\n    print('hello')\n", encoding="utf-8")
    return str(root)


def measures(source: str, table: Dict[str, float]) -> bool:
    try:
        return organism.distance(organism.check(source).outcomes or {}, table) <= organism.AGREES
    except organism.Rejected:
        return False


def run_case(engine: TurnEngine, case: Case, cwd: str) -> Dict[str, Any]:
    pane = _Recorder()
    state = TerminalState(mcp=pane)  # type: ignore[arg-type]
    started = time.monotonic()
    engine.run(state, case.prompt(cwd), pane, lambda: False)
    took = time.monotonic() - started
    said = "\n".join(pane.said)
    if said.startswith(("OSIRIS could not answer", "OSIRIS cannot compile")):  # nothing was measured
        raise RuntimeError(said)
    ok = bool(case.command and re.search(case.command, pane.command)) or \
        bool(case.say and re.search(case.say, said) and not pane.command)
    if case.reads:
        words = case.reads.split()
        ok = measures(state.organism, {b: float(p) for b, p in zip(words[::2], words[1::2])})
    planned = len(state.steps) >= case.steps or "&&" in pane.command  # kept for later, or chained into one line
    return {"kind": case.kind, "ok": ok and planned, "seconds": took,
            "got": pane.command or said, "steps": list(state.steps)}


def deduced(case: Case, cwd: str) -> str:
    from .context import parse_prompt

    return intent.deduce(parse_prompt(case.prompt(cwd))).kind


def bench(models: Sequence[str], show: bool = False) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for model in models:
        engine = TurnEngine(choose=lambda kind, request, override=None, m=model: routing.Route(m, "code", (), ("bench",)),
                            keep=lambda _m: None, inspect=_inspect, find=_find)
        rows = []
        with tempfile.TemporaryDirectory() as tmp:
            cwd = scratch_repo(Path(tmp))
            run_case(engine, Case(intent.CONVERSE, "hello", say="."), cwd)  # loads the model: not timed
            for case in CASES:
                row = run_case(engine, case, cwd)
                rows.append(row)
                if show and not row["ok"]:
                    print(f"  {model} missed {case.kind}: {case.request or case.screen[:60]!r} -> {row['got'][:120]!r} {row['steps']}")
        by: Dict[str, Any] = {}
        for kind in ["all"] + sorted({r["kind"] for r in rows}):
            some = [r for r in rows if kind in ("all", r["kind"])]
            by[kind] = {"n": len(some), "passed": sum(r["ok"] for r in some),
                        "median_s": round(statistics.median(r["seconds"] for r in some), 2)}
        out[model] = by
        print(model, json.dumps(by), flush=True)
    return out


def _find(program: str) -> Optional[str]:
    """This machine's programs, plus the ones the cases need."""
    return program if program in ("pytest", "python", "pip", "pip3") else policy.which(program)


def _inspect(command: str, cwd: str) -> str:
    """Look-ups in the scratch repository, without touching the real execution journal."""
    import shlex

    from .context import clean_buffer

    r = subprocess.run(shlex.split(command), cwd=cwd, capture_output=True, text=True, timeout=15)
    return clean_buffer(r.stdout + r.stderr, 2500) or f"(no output, exit {r.returncode})"


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("models", nargs="*", help="models to measure (default: every installed one that fits)")
    parser.add_argument("--show", action="store_true", help="print the cases each model missed")
    args = parser.parse_args(argv)
    target = routing.bench_path()
    names = args.models or [n for n in routing.installed_models()
                            if 4.0 <= routing.evidence_router.estimate_param_billions(n) <= routing.MAX_PARAMS_B]
    if not names:
        print("no models to measure: is Ollama running?")
        return 1
    with tempfile.TemporaryDirectory() as home:
        saved = os.environ.get("OSIRIS_HOME")
        os.environ["OSIRIS_HOME"] = home  # bench runs must not enter the real task ledger
        try:
            results = bench(names, args.show)
        finally:
            os.environ.pop("OSIRIS_HOME", None) if saved is None else os.environ.__setitem__("OSIRIS_HOME", saved)
    data = {"measured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "cases": len(CASES),
            "models": {**routing.load_bench(target), **results}}
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, target)
    print(f"written to {target}")
    return 0



if __name__ == "__main__":
    raise SystemExit(main())
