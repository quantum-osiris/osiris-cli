"""The authoritative specification of OSIRIS REPL commands (S118 P0-01).

Every slash command the REPL accepts is declared once here. The following are derived from this table:

- `osiris_repl.REPL_COMMANDS`, `CONSOLE_COMMANDS`, `READ_ONLY_COMMANDS` and `NEEDS_ARGUMENT`;
- the `/help` text (`render_help`);
- the command section of the architecture documentation (`render_markdown`, checked against
  `docs/architecture/COMMANDS.md`);
- argument validation (`check_invocation`).

`tests/test_command_registry.py` keeps the table honest:

- every advertised form reaches a handler instead of "Unknown command";
- every command the dispatch source handles is declared here;
- every command the console or `/architecture` mentions resolves here;
- an undeclared command still fails closed.

Routes:

- **repl:** a branch of `osiris_repl.dispatch_command`.
- **console:** claimed first by the Living Language Console router (`otc.run_command`).
- **console_late:** tried on the console router only after the REPL's own branches.
- **session:** ends the session.

Risk classes, from least to most consequential:

| class | effect |
|---|---|
| READ_ONLY | reads and prints |
| SESSION | changes only this session's display or voice |
| LOCAL_MODEL | runs a local model, which may append to the exchange ledger |
| LOCAL_STATE | writes OSIRIS state under `$OSIRIS_HOME`, such as notes, drafts or ledgers |
| PROPOSE | produces a pending candidate; nothing reaches the workspace before `/apply` |
| SUBPROCESS | runs local processes: sandboxes, simulators, benchmarks, adb |
| NETWORK | sends a request to a remote service |
| WORKSPACE_WRITE | writes repository files |
| SOFTWARE_UPDATE | fetches and reinstalls osiris-cli |
| EXTERNAL_WRITE | changes something outside this machine |

Authorization: `none`, `typed_only` (never from a menu key), `confirm` (an explicit confirm step or flag),
`exec_gate` (EXEC_GATE approval), or `disabled_in_repl` (refused here for at least one form).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Iterable, Optional, Tuple

ROUTES = ("repl", "console", "console_late", "session")
RISKS = ("READ_ONLY", "SESSION", "LOCAL_MODEL", "LOCAL_STATE", "PROPOSE", "SUBPROCESS", "NETWORK",
         "WORKSPACE_WRITE", "SOFTWARE_UPDATE", "EXTERNAL_WRITE")
AUTHS = ("none", "typed_only", "confirm", "exec_gate", "disabled_in_repl")
ARGS = ("none", "optional", "required")


@dataclass(frozen=True)
class CommandSpec:
    name: str
    route: str
    section: str
    risk: str
    auth: str
    forms: Tuple[Tuple[str, str], ...]          # (usage, summary), in help order
    aliases: Tuple[str, ...] = ()
    subcommands: Tuple[str, ...] = ()            # recognised first arguments (documented forms)
    args: str = "optional"                       # what may follow the name
    example: Optional[str] = None                # shown when a required argument is missing
    repl_branch: bool = False                    # dispatch_command also has its own branch for it
    notes: Tuple[str, ...] = field(default=())

    def __post_init__(self) -> None:
        assert self.name.startswith("/") and self.name == self.name.lower(), self.name
        assert self.route in ROUTES and self.risk in RISKS and self.auth in AUTHS and self.args in ARGS, self
        assert self.forms and all(u.split()[0] in (self.name, *self.aliases) for u, _ in self.forms), self.name
        assert self.args != "required" or self.example, self.name


def _c(name, route, section, risk, auth, *forms, **kw) -> CommandSpec:
    return CommandSpec(name, route, section, risk, auth, tuple(forms), **kw)


CONV, LOOK, RES, BUILD, DECIDE, EVID, QUANT, EXPL, EDGE, SESS = (
    "Conversation", "Look (read-only)", "Research", "Plan and build", "Decide",
    "Evidence and governance", "Quantum and compilation", "Exploratory simulations", "Edge and sync", "Session")
SECTION_ORDER = (CONV, LOOK, RES, BUILD, DECIDE, EVID, QUANT, EXPL, EDGE, SESS)

SPECS: Tuple[CommandSpec, ...] = (
    # ── Conversation ─────────────────────────────────────────────────────────────────────────────
    _c("/ask", "console", CONV, "LOCAL_MODEL", "none", ("/ask [question]", "Grounded answer (read-only); bare /ask asks what OSIRIS can do")),
    _c("/review", "repl", CONV, "LOCAL_MODEL", "none",
       ("/review", "Review the last paste by section (local loopback Ollama only; coverage reported)"),
       repl_branch=True),
    _c("/osiris", "repl", CONV, "READ_ONLY", "none", ("/osiris", "OSIRIS's core: step, held-out score, speaking gate"),
       repl_branch=True),
    _c("/nclm", "console", CONV, "READ_ONLY", "none", ("/nclm", "Same report as /osiris: the core and its speaking gate"),
       repl_branch=True),
    _c("/self", "repl", CONV, "LOCAL_MODEL", "none",
       ("/self <text>", "Hear the core's own raw voice, even before it has earned it (not a gate override)"),
       args="required", example="/self <text>", repl_branch=True),
    _c("/core", "repl", CONV, "LOCAL_MODEL", "none",
       ("/core [text]", "One draft from the core's own weights (default prompt: hello)"), repl_branch=True),
    _c("/mentor", "repl", CONV, "SESSION", "none",
       ("/mentor [model]", "Choose which local Ollama model speaks while the core learns"), repl_branch=True),
    _c("/voice", "repl", CONV, "SESSION", "none",
       ("/voice [core|mentor|fast|<model>]", "Choose the active voice; with no argument, show it"),
       subcommands=("core", "mentor", "fast"), repl_branch=True),
    _c("/fast", "repl", CONV, "SESSION", "none", ("/fast", "Toggle the mentor between its model and a small fast one"),
       aliases=("/f",), repl_branch=True),
    _c("/chat", "repl", CONV, "LOCAL_MODEL", "none", ("/chat <msg>", "Direct conversation via the local Ollama engine"),
       args="required", example="/chat <message>", repl_branch=True),
    _c("/gemini", "repl", CONV, "NETWORK", "none",
       ("/gemini [--dry] <q>", "Ask Gemini directly (advisory; redacted, budgeted, ledgered)"),
       args="required", example="/gemini <question>", repl_branch=True),
    _c("/plan", "console", CONV, "LOCAL_MODEL", "none", ("/plan <goal>", "The Architect's plan, as text only"),
       ("/plan brief N", "A critique of experiment brief N, as text only")),
    _c("/remember", "repl", CONV, "LOCAL_STATE", "none", ("/remember <fact>", "OSIRIS keeps this across sessions"),
       args="required", example="/remember <fact>", repl_branch=True),
    _c("/forget", "repl", CONV, "LOCAL_STATE", "none", ("/forget <words>", "Drop a remembered fact"),
       args="required", example="/forget <words>", repl_branch=True),
    _c("/focus", "console", CONV, "LOCAL_STATE", "none", ("/focus [text|clear]", "What you are working on")),
    _c("/intent", "console", CONV, "READ_ONLY", "none", ("/intent status", "Engine 1: the last intent card"),
       subcommands=("status",), repl_branch=True),
    _c("/engage", "console", CONV, "LOCAL_MODEL", "none", ("/engage", "Run the pipeline once on the last intent card")),
    _c("/reroute", "console", CONV, "LOCAL_STATE", "none",
       ("/reroute [class]", "The last message was routed wrong: re-route it and record the correction")),
    _c("/cancel", "console", CONV, "SESSION", "none", ("/cancel", "Cancel the current card and return to /home")),
    # ── Look (read-only) ─────────────────────────────────────────────────────────────────────────
    _c("/help", "repl", LOOK, "READ_ONLY", "none", ("/help", "This command manifest, generated from the command registry"),
       aliases=("help", "?", "/h"), repl_branch=True),
    _c("/welcome", "repl", LOOK, "READ_ONLY", "none",
       ("/welcome", "Guided tour: three read-only commands to start with (runs none)"), repl_branch=True),
    _c("/home", "console", LOOK, "READ_ONLY", "none", ("/home", "The menu: council and Next Best Action card"),
       ("/home stories", "The menu with backlog stories")),
    _c("/status", "repl", LOOK, "READ_ONLY", "none", ("/status", "Substrate, node, mesh and power on one screen"),
       aliases=("status",), repl_branch=True),
    _c("/check", "repl", LOOK, "READ_ONLY", "none",
       ("/check", "Verify ledger, runs and bench suite integrity"),
       ("/check trainer", "The trainer: checkpoint, step, held-out score"),
       ("/check git", "The workspace repository: branch, head, working tree"),
       ("/check ledger", "The exchange ledger's hash chain"),
       ("/check system", "This machine: substrate, memory, GPU"),
       ("/check evidence", "Evidence receipts and the claims register"),
       ("/check <probe>... [path|m3c]", "Several probes, then a confined read of one workspace file"),
       subcommands=("trainer", "git", "ledger", "system", "evidence"), repl_branch=True),
    _c("/why", "console", LOOK, "READ_ONLY", "none", ("/why", "Diagnosis and log of the last failed sandbox execution")),
    _c("/architecture", "repl", LOOK, "READ_ONLY", "none",
       ("/architecture", "Pipeline layers L0-L8: what implements each, live state, what is not built"),
       ("/architecture --export json|svg|html [--out PATH]", "Verification-aware map (writes only to --out)"),
       aliases=("/arch", "/layers"), repl_branch=True,
       notes=("--run-tests is refused in the REPL (it spawns pytest); run it from a shell",)),
    _c("/ledger", "repl", LOOK, "READ_ONLY", "none", ("/ledger", "Verify the SHA-256 evidence ledger and provenance"),
       ("/ledger verify [path]", "Verify one ledger file's hash chain"), aliases=("ledger",), subcommands=("verify",),
       repl_branch=True),
    _c("/power", "repl", LOOK, "READ_ONLY", "none", ("/power", "Edge/desktop power governor and thermal metrics"),
       aliases=("power",), repl_branch=True),
    _c("/firewall", "repl", LOOK, "READ_ONLY", "none", ("/firewall", "Source firewall and anti-loop quarantine logs"),
       aliases=("firewall",), repl_branch=True),
    _c("/ollama", "repl", LOOK, "READ_ONLY", "none", ("/ollama", "Local Ollama status and installed models"),
       aliases=("ollama",), repl_branch=True),
    _c("/browse", "repl", LOOK, "NETWORK", "none",
       ("/browse <url>", "Open a URL in your Chrome (headless) and read its title and text"),
       ("/browse --shot <path> <url>", "Screenshot a URL to <path>"),
       args="required", example="/browse https://news.ycombinator.com", repl_branch=True,
       notes=("Drives Windows Chrome/Edge via powershell.exe; Node Beta (WSL) only.",)),
    _c("/runs", "console", LOOK, "READ_ONLY", "none", ("/runs", "Hash-chained sprint runs and their candidates"),
       ("/runs stats", "Verified run history"),
       ("/runs --orphans", "Run directories no ledger entry vouches for"), subcommands=("stats", "--orphans")),
    _c("/run", "console", LOOK, "READ_ONLY", "none", ("/run show [id] [n]", "A run's candidates; with n, its code and test"),
       subcommands=("show", "--orphans"), repl_branch=True),
    _c("/facts", "console", LOOK, "READ_ONLY", "none", ("/facts", "What answers are grounded in")),
    _c("/suggest", "console", LOOK, "READ_ONLY", "none", ("/suggest", "Next best actions and their keys")),
    _c("/mentors", "console", LOOK, "READ_ONLY", "none", ("/mentors", "Which model the hidden tests favour (protege.py)")),
    _c("/consensus", "console", LOOK, "READ_ONLY", "none",
       ("/consensus", "Cross-reference recent activity against the provenance ledger (not a model vote)")),
    _c("/mesh", "repl", LOOK, "READ_ONLY", "none", ("/mesh", "Agent trust network and attribution display"),
       aliases=("mesh",), repl_branch=True),
    _c("/introspect", "repl", LOOK, "READ_ONLY", "none", ("/introspect", "Introspection engine and drift detection"),
       aliases=("introspect", "/introspection"), repl_branch=True),
    _c("/tasks", "repl", LOOK, "READ_ONLY", "none",
       ("/tasks", "Active work packages and the task-run ledger"),
       ("/tasks all", "Include integrated and superseded packages"),
       ("/tasks <task_id>", "One package: branch, head, next step, blockers, operations"),
       subcommands=("all",), repl_branch=True),
    _c("/resume", "repl", LOOK, "LOCAL_STATE", "none",
       ("/resume", "What can be picked up: active packages, dead operations"),
       ("/resume <task_id>", "Reconcile one package and show where to resume; nothing re-runs"),
       repl_branch=True),
    _c("/reconcile", "repl", LOOK, "LOCAL_STATE", "none",
       ("/reconcile", "Re-read git for active packages; dead operations -> INTERRUPTED"),
       ("/reconcile <task_id>", "The same for one package"), repl_branch=True),
    _c("/agents", "repl", LOOK, "READ_ONLY", "none",
       ("/agents", "Council roles, who owns active work, live resource leases"), repl_branch=True),
    _c("/doctor", "repl", LOOK, "READ_ONLY", "none",
       ("/doctor", "Local health: system, Ollama, ledgers, registry, gate, Node Alpha"), repl_branch=True),
    # ── Research ─────────────────────────────────────────────────────────────────────────────────
    _c("/experiment", "console", RES, "LOCAL_STATE", "none",
       ("/experiment [question]", "Guided, simulator-first experiment brief; saved as a draft (nothing runs)"),
       ("/experiment tetra1d", "The TETRA-1D brief"), subcommands=("tetra1d", "tetra"), repl_branch=True),
    _c("/experiments", "console", RES, "LOCAL_MODEL", "none", ("/experiments", "Experiment briefs; critique one")),
    _c("/research", "console_late", RES, "NETWORK", "none",
       ("/research <topic>", "Recent arXiv abstracts on a topic, fed to the core's learning loop"),
       ("/research show [item]", "Research lifecycle items, or one item's record"),
       ("/research verify <item>", "Replay one item's receipts and check its chain"),
       subcommands=("show", "verify"), repl_branch=True),
    _c("/lab", "console", RES, "READ_ONLY", "none", ("/lab", "Research lab: sources, concept map, hypotheses"),
       ("/lab dna", "Export the lab as DNA-Lang text")),
    _c("/import", "console_late", RES, "NETWORK", "none", ("/import [url]", "Save the last paste, or a fetched link, as a source")),
    _c("/sources", "console", RES, "READ_ONLY", "none", ("/sources", "Indexed sources and citations")),
    _c("/source", "console", RES, "READ_ONLY", "none", ("/source <id>", "One source")),
    _c("/map", "console", RES, "READ_ONLY", "none", ("/map", "Cross-field concept map")),
    _c("/hypothesis", "console", RES, "LOCAL_STATE", "none", ("/hypothesis", "Draft a hypothesis (guided)"),
       ("/hypothesis hyp-N", "Show one hypothesis"), ("/hypothesis adopt N", "Draft from /hypotheses draft N")),
    _c("/hypotheses", "console", RES, "READ_ONLY", "none", ("/hypotheses", "Current hypotheses")),
    _c("/outcome", "console", RES, "LOCAL_STATE", "none",
       ("/outcome hyp-N supported|refuted|inconclusive <run-...|bench-...>", "Record an outcome; verified evidence only"),
       args="required", example="/outcome hyp-1 inconclusive run-<id>"),
    _c("/trial", "console", RES, "SUBPROCESS", "none",
       ("/trial [strategy] [model]", "Prompt-strategy trial against its control"), ("/trial last", "The last trial")),
    _c("/evolve", "console", RES, "SUBPROCESS", "confirm",
       ("/evolve [noise]", "Preflight a bounded organism run on the local simulator"),
       ("/evolve [noise] now", "Run it"), ("/evolve last", "The last run")),
    _c("/discover", "console", RES, "NETWORK", "confirm",
       ("/discover <question>", "Preflight: shows exactly what would leave the device"),
       ("/discover approve", "Run that session (Gemini proposes; arXiv and code verify)"),
       ("/discover last", "The last session")),
    _c("/capabilities", "console", RES, "READ_ONLY", "none", ("/capabilities", "The only functions an organism may call")),
    _c("/vision", "console_late", RES, "NETWORK", "none",
       ("/vision latest", "Digest the newest screenshot with Gemini into the prompt library"),
       ("/vision sync-sprint", "Turn the latest vision digest into sprint stories"),
       subcommands=("latest", "sync-sprint"), args="required", example="/vision latest"),
    _c("/dd", "console_late", RES, "SUBPROCESS", "none",
       ("/dd search", "Run the preregistered NCLM-vs-baseline DD-sequence pilot"),
       ("/dd pretrain", "Train the DD-focused checkpoint on the filtered corpus"),
       ("/dd programmatic", "The programmatic DD pass"),
       subcommands=("search", "pretrain", "programmatic"), args="required", example="/dd search"),
    _c("/ingest", "console", RES, "LOCAL_STATE", "none", ("/ingest <path>", "Lossless byte-exact file ingestion"),
       ("/ingest verify <sha256>", "Verify an ingested artifact"), aliases=("ingest",), repl_branch=True),
    _c("/digest", "console", RES, "LOCAL_STATE", "none",
       ("/digest <filepath>", "Ingest a document into the living context in one piece"),
       aliases=("digest",), repl_branch=True),
    _c("/retrieval", "repl", RES, "LOCAL_STATE", "none",
       ("/retrieval [subcommand]", "SciFact retrieval: status, load-scifact, build-index, run, evaluate, capsule, "
        "verify, query, unload. Ranks evidence capsules only, never truth verdicts"),
       subcommands=("status", "load-scifact", "build-index", "run", "evaluate", "capsule", "verify", "query", "unload"),
       repl_branch=True),
    _c("/google", "repl", RES, "NETWORK", "none",
       ("/google [subcommand]", "Read-only Google Drive, Notebooks and Gmail knowledge connector: status, "
        "drive, ingest-drive, notebooks, gmail, ingest-gmail, mcp. Secret-screened, learnable=False"),
       subcommands=("status", "drive", "ingest-drive", "notebooks", "gmail", "ingest-gmail", "mcp"),
       aliases=("google",),
       repl_branch=True),
    # ── Plan and build ───────────────────────────────────────────────────────────────────────────
    _c("/gap", "console", BUILD, "LOCAL_STATE", "none", ("/gap [outcome]", "Guided capability-gap draft (inert until activated)")),
    _c("/gaps", "console", BUILD, "READ_ONLY", "none", ("/gaps", "Review gap drafts; activation is explicit")),
    _c("/ignite", "repl", BUILD, "LOCAL_STATE", "none", ("/ignite", "Active gaps become backlog stories"),
       aliases=("ignite",), repl_branch=True),
    _c("/metamorphosis", "console_late", BUILD, "LOCAL_STATE", "none", ("/metamorphosis", "Console spelling of /ignite")),
    _c("/sprint", "console", BUILD, "SUBPROCESS", "none", ("/sprint", "Status and usage"), ("/sprint plan", "Plan stories"),
       ("/sprint execute [#id]", "Run a story in the sandbox; results are proposals"), ("/sprint review", "Review results"),
       subcommands=("plan", "execute", "review")),
    _c("/code", "repl", BUILD, "PROPOSE", "exec_gate",
       ("/code [--model M] <task>", "Local model with tools: confined reads, proposed writes (/apply), approved commands"),
       args="required", example="/code explain osiris_cli/living.py", repl_branch=True),
    _c("/propose", "console_late", BUILD, "PROPOSE", "none",
       ("/propose <relative_py_path> :: <goal>", "Three candidates side by side; the selected one is pending"),
       args="required", example="/propose osiris_cli/x.py :: <goal>"),
    _c("/auto-enhance", "console_late", BUILD, "PROPOSE", "none",
       ("/auto-enhance", "Ask a local coder for one narrow improvement; routed through the proposed-write gate")),
    _c("/bench", "console", BUILD, "SUBPROCESS", "none",
       ("/bench [model|gemini] [all|task,task] [k=N]", "Score a mentor on the hidden-test suite"),
       ("/bench log", "The bench ledger")),
    _c("/skills", "repl", BUILD, "READ_ONLY", "none", ("/skills [list|audit]", "List or audit ./.agents/skills and ~/.agents/skills"),
       subcommands=("list", "audit"), repl_branch=True),
    _c("/skill", "repl", BUILD, "SUBPROCESS", "exec_gate",
       ("/skill <name> [task]", "Hydrate and run a verified skill under EXEC_GATE and SYS-024"),
       args="required", example="/skill osiris-preflight-check", repl_branch=True),
    _c("/trio", "repl", BUILD, "READ_ONLY", "disabled_in_repl",
       ("/trio plan <repo> [--patch FILE]", "Inspect what a governed trio run would do"),
       ("/trio run ...", "Refused in the REPL until an enforceable sandbox exists"), subcommands=("plan", "run"),
       repl_branch=True),
    _c("/learn", "repl", BUILD, "LOCAL_STATE", "confirm",
       ("/learn [N]", "Local ALife evolution steps"), ("/learn last", "Review card for the latest pasted input"),
       ("/learn last <dest>", "Pending proposal: notes [title], facts, or training"),
       ("/learn confirm <id>", "Confirm a pending proposal (the durable write)"),
       ("/learn cancel <id>", "Cancel a pending proposal"), ("/learn status", "Learning ledger, proposals, queue"),
       aliases=("learn",), repl_branch=True),
    _c("/unlearn", "repl", BUILD, "LOCAL_STATE", "confirm",
       ("/unlearn <id> [--confirm]", "Preview a tombstone; --confirm writes it"), aliases=("unlearn",),
       repl_branch=True),
    _c("/train", "repl", BUILD, "SUBPROCESS", "none",
       ("/train [start H|stop|rescore|probe [freeze]]", "Overnight batch training (status by default)"),
       subcommands=("start", "stop", "rescore", "probe"), repl_branch=True),
    # ── Decide ───────────────────────────────────────────────────────────────────────────────────
    _c("/apply", "console", DECIDE, "WORKSPACE_WRITE", "typed_only",
       ("/apply", "Write the pending proposal (typed, never a menu key)"), repl_branch=True),
    _c("/discard", "console", DECIDE, "LOCAL_STATE", "typed_only", ("/discard", "Drop the pending proposal"),
       repl_branch=True),
    _c("/gate", "repl", DECIDE, "SESSION", "none",
       ("/gate [strict|auto]", "Inspect or set EXEC_GATE (never alters the SYS-026 speaking gate)"),
       subcommands=("strict", "auto"), repl_branch=True),
    # ── Evidence and governance ──────────────────────────────────────────────────────────────────
    _c("/legit", "repl", EVID, "READ_ONLY", "none",
       ("/legit <text|ID|list>", "Is a claim legit? Verdicts from the claims register, with evidence"),
       args="required", example="/legit list", repl_branch=True),
    _c("/closure", "repl", EVID, "READ_ONLY", "none",
       ("/closure verify [dir]", "Verify a claim pack's closure.json and artifact SHA-256 hashes (default: .)"),
       aliases=("closure",), subcommands=("verify",), repl_branch=True),
    _c("/provenance", "repl", EVID, "READ_ONLY", "none", ("/provenance", "Claim provenance (claim_provenance.py)"),
       repl_branch=True),
    _c("/quarantine", "repl", EVID, "LOCAL_STATE", "none", ("/quarantine", "Quarantined inputs (quarantine.py)"),
       repl_branch=True),
    _c("/candidates", "repl", EVID, "READ_ONLY", "none", ("/candidates", "Multi-candidate bundles (multi_candidate.py)"),
       repl_branch=True),
    _c("/clusters", "repl", EVID, "READ_ONLY", "none", ("/clusters", "Failure clusters (failure_clustering.py)"),
       repl_branch=True),
    _c("/calibration", "repl", EVID, "READ_ONLY", "none", ("/calibration", "Calibration records"), repl_branch=True),
    _c("/models", "repl", EVID, "READ_ONLY", "none", ("/models", "Evidence-weighted model routing (evidence_router.py)"),
       aliases=("/route",), repl_branch=True),
    _c("/route", "repl", EVID, "READ_ONLY", "none", ("/route", "Same as /models"), repl_branch=True),
    _c("/codebase", "repl", EVID, "READ_ONLY", "none", ("/codebase", "Repository map of the workspace"),
       aliases=("/repo",), repl_branch=True),
    _c("/repo", "repl", EVID, "READ_ONLY", "none", ("/repo", "Same as /codebase"), repl_branch=True),
    _c("/plan-check", "repl", EVID, "READ_ONLY", "none", ("/plan-check <plan_v1.json>", "Validate a plan_v1 document's gates"),
       args="required", example="/plan-check plan_v1.json", repl_branch=True),
    _c("/eval-audit", "repl", EVID, "READ_ONLY", "none", ("/eval-audit qkernel <run_dir>", "Reproducible-evaluation audit"),
       args="required", example="/eval-audit qkernel <run_dir>", repl_branch=True),
    _c("/physics", "repl", EVID, "READ_ONLY", "none",
       ("/physics <check> k=v", "Physics bounds: thrust, rim, metric, chsh, efficiency, entropy, dd"),
       args="required", example="/physics chsh", repl_branch=True),
    _c("/readiness", "repl", QUANT, "READ_ONLY", "none", ("/readiness", "Quantum readiness report (quantum_readiness.py)"),
       repl_branch=True),
    # ── Quantum and compilation ──────────────────────────────────────────────────────────────────
    _c("/compile", "repl", QUANT, "READ_ONLY", "none",
       ("/compile [file.dna]", "Toolchain status, or canonical parse/check/lower and LCID"),
       ("/compile tket <file.dna> [target]", "TKET receipt for a Quantinuum target (no submission)"),
       ("/compile lcid <file.dna> [lcid]", "LCID and DD parity; compare with an expected LCID"),
       ("/compile pcid <file.dna> [backend]", "OpenQASM 3 and PCID (default aer_simulator)"),
       subcommands=("tket", "lcid", "pcid"), repl_branch=True),
    _c("/nexus", "repl", QUANT, "READ_ONLY", "none",
       ("/nexus verify", "Verify the Nexus receipt and disposition hash chains"),
       subcommands=("verify",), repl_branch=True),
    _c("/quantinuum", "repl", QUANT, "READ_ONLY", "none",
       ("/quantinuum [targets|status|help|...]", "Read-only Quantinuum targets and deterministic pre-flight"),
       aliases=("quantinuum",), repl_branch=True),
    _c("/dna", "repl", QUANT, "LOCAL_MODEL", "none",
       ('/dna "<intent>"', "Synthesize a DNA-Lang organism and verify it through AST, semantics and IR"),
       aliases=("dna",), args="required", example='/dna "<intent>"', repl_branch=True),
    _c("/tetra1d", "repl", QUANT, "SUBPROCESS", "none",
       ("/tetra1d", "TETRA-1D SWAP_01 analytical phase-lock and Strang compilation benchmark"),
       aliases=("tetra1d",), repl_branch=True),
    _c("/benchmark", "repl", QUANT, "SUBPROCESS", "none", ("/benchmark flywheel", "Flywheel tau-sweep with Merkle proof"),
       ("/benchmark llm", "Comparative LLM benchmark"), aliases=("benchmark",), subcommands=("flywheel", "llm"),
       repl_branch=True),
    # ── Exploratory simulations ──────────────────────────────────────────────────────────────────
    _c("/swarm", "repl", EXPL, "SUBPROCESS", "none", ("/swarm [N]", "Local Aer-backed DD simulation with hash-chained telemetry"),
       aliases=("swarm",), repl_branch=True),
    _c("/sim", "repl", EXPL, "LOCAL_STATE", "none", ("/sim [ticks]", "Step the local ALife simulation (organism_sim)"),
       aliases=("sim",), repl_branch=True),
    _c("/organism", "console", EXPL, "LOCAL_STATE", "none", ("/organism status", "Engine 3 status"),
       ("/organism alerts", "Engine 3 alerts")),
    _c("/mutate", "repl", EXPL, "LOCAL_STATE", "none", ("/mutate", "W2 mutation, XY4 injection and claim-pack closure"),
       aliases=("mutate",), repl_branch=True),
    _c("/tournament", "repl", EXPL, "LOCAL_MODEL", "none", ("/tournament", "ELO tournament benchmark"),
       aliases=("tournament",), repl_branch=True),
    _c("/bridges", "repl", EXPL, "LOCAL_STATE", "none", ("/bridges", "Run the CRSM physics bridges"),
       aliases=("bridges",), repl_branch=True),
    _c("/validate", "repl", EXPL, "LOCAL_STATE", "none", ("/validate", "Adversarial bridge sensitivity validation"),
       aliases=("validate",), repl_branch=True),
    _c("/forge", "repl", EXPL, "LOCAL_STATE", "none", ("/forge [geometry]", "Forge manufacturing pipeline (mesh output)"),
       aliases=("forge",), repl_branch=True),
    # ── Edge and sync ────────────────────────────────────────────────────────────────────────────
    _c("/sync", "repl", EDGE, "SUBPROCESS", "none", ("/sync [status|plan]", "Dual-node sync diagnostics and runbook"),
       aliases=("sync",), subcommands=("status", "plan"), repl_branch=True),
    _c("/provision", "repl", EDGE, "SUBPROCESS", "none",
       ("/provision [status|discover|check]", "Edge provisioner: adb discovery and loopback tunnel checks"),
       aliases=("provision", "/edge", "edge"), repl_branch=True),
    _c("/edge", "repl", EDGE, "SUBPROCESS", "none", ("/edge [status|discover|check]", "Same as /provision"),
       repl_branch=True),
    _c("/pr", "repl", EDGE, "NETWORK", "none", ("/pr [status|list|view <id>]", "Inspect pull requests (read-only)"),
       ("/pr checks <id> | /pr repos", "CI checks of a PR; your repositories"),
       ("/pr list -R owner/name", "Another repository; outside a checkout the osiris-cli checkout is used"),
       aliases=("pr",), subcommands=("status", "list", "view", "checks", "repos"), repl_branch=True),
    _c("/tap", "console", EDGE, "SESSION", "none",
       ("/tap", "Android bottom sheet for /home; a tapped entry goes through the same checks as a typed key")),
    _c("/ui", "console", SESS, "SESSION", "none", ("/ui [rich|plain|access]", "Console interface mode")),
    # ── Session ──────────────────────────────────────────────────────────────────────────────────
    _c("/clean", "repl", SESS, "SESSION", "none", ("/clean", "Toggle compact view"), aliases=("/c", "/compact"),
       repl_branch=True),
    _c("/update", "repl", SESS, "SOFTWARE_UPDATE", "none", ("/update", "Upgrade osiris-cli from GitHub and restart"),
       aliases=("update",), repl_branch=True),
    _c("/publish", "repl", SESS, "EXTERNAL_WRITE", "none",
       ("/publish [file]", "Deposit a manuscript under the OCCR ReleaseGate"), aliases=("publish",), repl_branch=True),
    _c("/q", "session", SESS, "SESSION", "none", ("/exit", "End the session"), ("/quit", "End the session"),
       aliases=("/exit", "/quit", "exit", "quit"), repl_branch=True),
)

BY_NAME: Dict[str, CommandSpec] = {}
for _s in SPECS:
    assert _s.name not in BY_NAME, f"duplicate command {_s.name}"
    BY_NAME[_s.name] = _s
ALIASES: Dict[str, str] = {}
for _s in SPECS:
    for _a in _s.aliases:
        # A spelling that is also a command of its own keeps its own spec (/route, /repo, /edge).
        if _a not in BY_NAME:
            assert _a not in ALIASES or ALIASES[_a] == _s.name, f"alias {_a} claimed twice"
            ALIASES[_a] = _s.name


def lookup(word: str) -> Optional[CommandSpec]:
    """The spec for a first word (a name or alias), or None. Undeclared words are not commands."""
    w = word.lower()
    return BY_NAME.get(w) or (BY_NAME.get(ALIASES[w]) if w in ALIASES else None)


def names(*, route: Optional[Iterable[str]] = None, risk: Optional[Iterable[str]] = None) -> frozenset:
    r, k = (set(route) if route else None), (set(risk) if risk else None)
    return frozenset(s.name for s in SPECS if (r is None or s.route in r) and (k is None or s.risk in k))


def repl_branch_names() -> frozenset:
    return frozenset(s.name for s in SPECS if s.repl_branch)


def needs_argument() -> Dict[str, str]:
    return {s.name: s.example for s in SPECS if s.args == "required"}


@dataclass(frozen=True)
class Invocation:
    spec: Optional[CommandSpec]
    ok: bool
    message: str = ""


def check_invocation(line: str) -> Invocation:
    """Validate a one-line command against its spec before dispatch. Unknown words are not commands."""
    parts = line.strip().split()
    if not parts:
        return Invocation(None, False, "empty")
    spec = lookup(parts[0])
    if spec is None:
        return Invocation(None, False, f"unknown command {parts[0]!r}")
    if spec.args == "required" and len(parts) == 1:
        return Invocation(spec, False, f"Usage: {spec.forms[0][0]} -- {spec.name} needs more words, "
                                       f"for example: {spec.example}")
    if spec.args == "none" and len(parts) > 1:
        return Invocation(spec, False, f"{spec.name} takes no arguments")
    return Invocation(spec, True)


def render_help(width: int = 100) -> str:
    """The /help manifest: every command, by section, with its risk class and authorization."""
    import textwrap

    out = ["", "OSIRIS commands (generated from osiris_cli/command_registry.py)", ""]
    col = 34
    text_width = max(30, width - col - 6)

    def emit(usage: str, text: str) -> None:
        lines = textwrap.wrap(text, text_width, break_long_words=False, break_on_hyphens=False) or [""]
        if len(usage) > col:          # a long usage gets its own line; the text starts under it
            out.append(f"    {usage}")
            out.extend(f"    {'':<{col}} {ln}" for ln in lines)
        else:
            out.append(f"    {usage:<{col}} {lines[0]}")
            out.extend(f"    {'':<{col}} {ln}" for ln in lines[1:])

    for section in SECTION_ORDER:
        specs = [s for s in SPECS if s.section == section]
        if not specs:
            continue
        out.append(f"  {section}")
        for s in specs:
            tag = s.risk if s.auth == "none" else f"{s.risk}, {s.auth}"
            for i, (usage, summary) in enumerate(s.forms):
                emit(usage, f"{summary}  [{tag}]" if i == 0 else summary)
        out.append("")
    out.append("  Other input")
    emit("!<cmd> [args]", "A bounded subprocess under EXEC_GATE, with a SHA-256 receipt")
    emit("<any text>", "Talk to OSIRIS (commands need a leading /)")
    out.append("")
    out.extend("  " + ln for ln in textwrap.wrap("Risk classes: " + ", ".join(RISKS), max(40, width - 4)))
    out.append("")
    return "\n".join(out)


def render_markdown() -> str:
    """docs/architecture/COMMANDS.md: the same table, for the architecture documentation."""
    rows = ["# OSIRIS REPL commands", "",
            "Generated from `osiris_cli/command_registry.py` by `python -m osiris_cli.command_registry --markdown`.",
            "`tests/test_command_registry.py` fails if this file and the registry disagree.", "",
            "| command | forms | route | risk | authorization |", "|---|---|---|---|---|"]
    for section in SECTION_ORDER:
        for s in (x for x in SPECS if x.section == section):
            forms = "<br>".join(f"`{u}`" for u, _ in s.forms).replace("|", "\\|")
            names_ = ", ".join(f"`{n}`" for n in (s.name, *s.aliases))
            rows.append(f"| {names_} | {forms} | {s.route} | {s.risk} | {s.auth} |")
    counts = {r: sum(1 for s in SPECS if s.risk == r) for r in RISKS}
    rows += ["", f"{len(SPECS)} commands. By risk: " + ", ".join(f"{k} {v}" for k, v in counts.items() if v) + ".", ""]
    return "\n".join(rows)


if __name__ == "__main__":  # pragma: no cover - documentation generator
    import sys
    print(render_markdown() if "--markdown" in sys.argv else render_help(), end="")
