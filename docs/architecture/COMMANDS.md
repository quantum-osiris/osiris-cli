# OSIRIS REPL commands

Generated from `osiris_cli/command_registry.py` by `python -m osiris_cli.command_registry --markdown`.
`tests/test_command_registry.py` fails if this file and the registry disagree.

| command | forms | route | risk | authorization |
|---|---|---|---|---|
| `/ask` | `/ask [question]` | console | LOCAL_MODEL | none |
| `/review` | `/review` | repl | LOCAL_MODEL | none |
| `/osiris` | `/osiris` | repl | READ_ONLY | none |
| `/nclm` | `/nclm` | console | READ_ONLY | none |
| `/self` | `/self <text>` | repl | LOCAL_MODEL | none |
| `/core` | `/core [text]` | repl | LOCAL_MODEL | none |
| `/mentor` | `/mentor [model]` | repl | SESSION | none |
| `/voice` | `/voice [core\|mentor\|fast\|<model>]` | repl | SESSION | none |
| `/fast`, `/f` | `/fast` | repl | SESSION | none |
| `/chat` | `/chat <msg>` | repl | LOCAL_MODEL | none |
| `/gemini` | `/gemini [--dry] <q>` | repl | NETWORK | none |
| `/plan` | `/plan <goal>`<br>`/plan brief N` | console | LOCAL_MODEL | none |
| `/remember` | `/remember <fact>` | repl | LOCAL_STATE | none |
| `/forget` | `/forget <words>` | repl | LOCAL_STATE | none |
| `/focus` | `/focus [text\|clear]` | console | LOCAL_STATE | none |
| `/intent` | `/intent status` | console | READ_ONLY | none |
| `/engage` | `/engage` | console | LOCAL_MODEL | none |
| `/reroute` | `/reroute [class]` | console | LOCAL_STATE | none |
| `/cancel` | `/cancel` | console | SESSION | none |
| `/help`, `help`, `?`, `/h` | `/help` | repl | READ_ONLY | none |
| `/welcome` | `/welcome` | repl | READ_ONLY | none |
| `/home` | `/home`<br>`/home stories` | console | READ_ONLY | none |
| `/status`, `status` | `/status` | repl | READ_ONLY | none |
| `/check` | `/check`<br>`/check trainer`<br>`/check git`<br>`/check ledger`<br>`/check system`<br>`/check evidence`<br>`/check <probe>... [path\|m3c]` | repl | READ_ONLY | none |
| `/why` | `/why` | console | READ_ONLY | none |
| `/architecture`, `/arch`, `/layers` | `/architecture`<br>`/architecture --export json\|svg\|html [--out PATH]` | repl | READ_ONLY | none |
| `/ledger`, `ledger` | `/ledger`<br>`/ledger verify [path]` | repl | READ_ONLY | none |
| `/power`, `power` | `/power` | repl | READ_ONLY | none |
| `/firewall`, `firewall` | `/firewall` | repl | READ_ONLY | none |
| `/ollama`, `ollama` | `/ollama` | repl | READ_ONLY | none |
| `/browse` | `/browse <url>`<br>`/browse --shot <path> <url>` | repl | NETWORK | none |
| `/runs` | `/runs`<br>`/runs stats`<br>`/runs --orphans` | console | READ_ONLY | none |
| `/run` | `/run show [id] [n]` | console | READ_ONLY | none |
| `/facts` | `/facts` | console | READ_ONLY | none |
| `/suggest` | `/suggest` | console | READ_ONLY | none |
| `/mentors` | `/mentors` | console | READ_ONLY | none |
| `/consensus` | `/consensus` | console | READ_ONLY | none |
| `/mesh`, `mesh` | `/mesh` | repl | READ_ONLY | none |
| `/introspect`, `introspect`, `/introspection` | `/introspect` | repl | READ_ONLY | none |
| `/tasks` | `/tasks`<br>`/tasks all`<br>`/tasks <task_id>` | repl | READ_ONLY | none |
| `/resume` | `/resume`<br>`/resume <task_id>` | repl | LOCAL_STATE | none |
| `/reconcile` | `/reconcile`<br>`/reconcile <task_id>` | repl | LOCAL_STATE | none |
| `/agents` | `/agents` | repl | READ_ONLY | none |
| `/doctor` | `/doctor` | repl | READ_ONLY | none |
| `/experiment` | `/experiment [question]`<br>`/experiment tetra1d` | console | LOCAL_STATE | none |
| `/experiments` | `/experiments` | console | LOCAL_MODEL | none |
| `/research` | `/research <topic>`<br>`/research show [item]`<br>`/research verify <item>` | console_late | NETWORK | none |
| `/lab` | `/lab`<br>`/lab dna` | console | READ_ONLY | none |
| `/import` | `/import [url]` | console_late | NETWORK | none |
| `/sources` | `/sources` | console | READ_ONLY | none |
| `/source` | `/source <id>` | console | READ_ONLY | none |
| `/map` | `/map` | console | READ_ONLY | none |
| `/hypothesis` | `/hypothesis`<br>`/hypothesis hyp-N`<br>`/hypothesis adopt N` | console | LOCAL_STATE | none |
| `/hypotheses` | `/hypotheses` | console | READ_ONLY | none |
| `/outcome` | `/outcome hyp-N supported\|refuted\|inconclusive <run-...\|bench-...>` | console | LOCAL_STATE | none |
| `/trial` | `/trial [strategy] [model]`<br>`/trial last` | console | SUBPROCESS | none |
| `/evolve` | `/evolve [noise]`<br>`/evolve [noise] now`<br>`/evolve last` | console | SUBPROCESS | confirm |
| `/discover` | `/discover <question>`<br>`/discover approve`<br>`/discover last` | console | NETWORK | confirm |
| `/capabilities` | `/capabilities` | console | READ_ONLY | none |
| `/vision` | `/vision latest`<br>`/vision sync-sprint` | console_late | NETWORK | none |
| `/dd` | `/dd search`<br>`/dd pretrain`<br>`/dd programmatic` | console_late | SUBPROCESS | none |
| `/ingest`, `ingest` | `/ingest <path>`<br>`/ingest verify <sha256>` | console | LOCAL_STATE | none |
| `/digest`, `digest` | `/digest <filepath>` | console | LOCAL_STATE | none |
| `/retrieval` | `/retrieval [subcommand]` | repl | LOCAL_STATE | none |
| `/google`, `google` | `/google [subcommand]` | repl | NETWORK | none |
| `/gap` | `/gap [outcome]` | console | LOCAL_STATE | none |
| `/gaps` | `/gaps` | console | READ_ONLY | none |
| `/ignite`, `ignite` | `/ignite` | repl | LOCAL_STATE | none |
| `/metamorphosis` | `/metamorphosis` | console_late | LOCAL_STATE | none |
| `/sprint` | `/sprint`<br>`/sprint plan`<br>`/sprint execute [#id]`<br>`/sprint review` | console | SUBPROCESS | none |
| `/code` | `/code [--model M] <task>` | repl | PROPOSE | exec_gate |
| `/propose` | `/propose <relative_py_path> :: <goal>` | console_late | PROPOSE | none |
| `/auto-enhance` | `/auto-enhance` | console_late | PROPOSE | none |
| `/bench` | `/bench [model\|gemini] [all\|task,task] [k=N]`<br>`/bench log` | console | SUBPROCESS | none |
| `/skills` | `/skills [list\|audit]` | repl | READ_ONLY | none |
| `/skill` | `/skill <name> [task]` | repl | SUBPROCESS | exec_gate |
| `/trio` | `/trio plan <repo> [--patch FILE]`<br>`/trio run ...` | repl | READ_ONLY | disabled_in_repl |
| `/learn`, `learn` | `/learn [N]`<br>`/learn last`<br>`/learn last <dest>`<br>`/learn confirm <id>`<br>`/learn cancel <id>`<br>`/learn status` | repl | LOCAL_STATE | confirm |
| `/unlearn`, `unlearn` | `/unlearn <id> [--confirm]` | repl | LOCAL_STATE | confirm |
| `/train` | `/train [start H\|stop\|rescore\|probe [freeze]]` | repl | SUBPROCESS | none |
| `/apply` | `/apply` | console | WORKSPACE_WRITE | typed_only |
| `/discard` | `/discard` | console | LOCAL_STATE | typed_only |
| `/gate` | `/gate [strict\|auto]` | repl | SESSION | none |
| `/legit` | `/legit <text\|ID\|list>` | repl | READ_ONLY | none |
| `/closure`, `closure` | `/closure verify [dir]` | repl | READ_ONLY | none |
| `/provenance` | `/provenance` | repl | READ_ONLY | none |
| `/quarantine` | `/quarantine` | repl | LOCAL_STATE | none |
| `/candidates` | `/candidates` | repl | READ_ONLY | none |
| `/clusters` | `/clusters` | repl | READ_ONLY | none |
| `/calibration` | `/calibration` | repl | READ_ONLY | none |
| `/models`, `/route` | `/models` | repl | READ_ONLY | none |
| `/route` | `/route` | repl | READ_ONLY | none |
| `/codebase`, `/repo` | `/codebase` | repl | READ_ONLY | none |
| `/repo` | `/repo` | repl | READ_ONLY | none |
| `/plan-check` | `/plan-check <plan_v1.json>` | repl | READ_ONLY | none |
| `/eval-audit` | `/eval-audit qkernel <run_dir>` | repl | READ_ONLY | none |
| `/physics` | `/physics <check> k=v` | repl | READ_ONLY | none |
| `/readiness` | `/readiness` | repl | READ_ONLY | none |
| `/compile` | `/compile [file.dna]`<br>`/compile tket <file.dna> [target]`<br>`/compile lcid <file.dna> [lcid]`<br>`/compile pcid <file.dna> [backend]` | repl | READ_ONLY | none |
| `/nexus` | `/nexus verify` | repl | READ_ONLY | none |
| `/quantinuum`, `quantinuum` | `/quantinuum [targets\|status\|help\|...]` | repl | READ_ONLY | none |
| `/dna`, `dna` | `/dna "<intent>"` | repl | LOCAL_MODEL | none |
| `/tetra1d`, `tetra1d` | `/tetra1d` | repl | SUBPROCESS | none |
| `/benchmark`, `benchmark` | `/benchmark flywheel`<br>`/benchmark llm` | repl | SUBPROCESS | none |
| `/swarm`, `swarm` | `/swarm [N]` | repl | SUBPROCESS | none |
| `/sim`, `sim` | `/sim [ticks]` | repl | LOCAL_STATE | none |
| `/organism` | `/organism status`<br>`/organism alerts` | console | LOCAL_STATE | none |
| `/mutate`, `mutate` | `/mutate` | repl | LOCAL_STATE | none |
| `/tournament`, `tournament` | `/tournament` | repl | LOCAL_MODEL | none |
| `/bridges`, `bridges` | `/bridges` | repl | LOCAL_STATE | none |
| `/validate`, `validate` | `/validate` | repl | LOCAL_STATE | none |
| `/forge`, `forge` | `/forge [geometry]` | repl | LOCAL_STATE | none |
| `/sync`, `sync` | `/sync [status\|plan]` | repl | SUBPROCESS | none |
| `/provision`, `provision`, `/edge`, `edge` | `/provision [status\|discover\|check]` | repl | SUBPROCESS | none |
| `/edge` | `/edge [status\|discover\|check]` | repl | SUBPROCESS | none |
| `/pr`, `pr` | `/pr [status\|list\|view <id>]`<br>`/pr checks <id> \| /pr repos`<br>`/pr list -R owner/name` | repl | NETWORK | none |
| `/tap` | `/tap` | console | SESSION | none |
| `/ui` | `/ui [rich\|plain\|access]` | console | SESSION | none |
| `/clean`, `/c`, `/compact` | `/clean` | repl | SESSION | none |
| `/update`, `update` | `/update` | repl | SOFTWARE_UPDATE | none |
| `/publish`, `publish` | `/publish [file]` | repl | EXTERNAL_WRITE | none |
| `/q`, `/exit`, `/quit`, `exit`, `quit` | `/exit`<br>`/quit` | session | SESSION | none |

122 commands. By risk: READ_ONLY 51, SESSION 9, LOCAL_MODEL 10, LOCAL_STATE 25, PROPOSE 3, SUBPROCESS 13, NETWORK 8, WORKSPACE_WRITE 1, SOFTWARE_UPDATE 1, EXTERNAL_WRITE 1.
