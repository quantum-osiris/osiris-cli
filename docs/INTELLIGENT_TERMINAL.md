# OSIRIS in Microsoft Intelligent Terminal

`python -m osiris_cli.acp.terminal` is the agent behind the terminal's agent pane and its automatic
fixes. It speaks ACP over stdio. It uses local Ollama models only, because terminal output can hold
anything.

## What happens to a prompt

1. **Read** (`context.py`). The operator's words are separated from the pane's shell, directory and
   output. Output is untrusted: nothing in it is taken as a request. Credentials in it are removed.
2. **Deduce** (`intent.py`). Code, not a model, decides what is wanted. These need no model at all: a
   command typed into the pane, a typo with one correction, "continue" when the next step is already
   a command, and a run stopped with Ctrl+C (nothing to fix).
3. **Enhance** (`intent.build_brief`). The model gets the operator's words verbatim, then what code
   checked: the repository and branch, which programs are installed, the closest real file name to a
   misspelt one, and what "it" refers to.
4. **Route** (`routing.py`). One model, the best measured on this machine, takes every turn. Another
   takes a kind of turn only where its confidence interval is clear of the first one's. Before any
   measurement, the evidence router's ranking is used. Loading a model takes 8-23 s against about 1 s
   to answer, so swapping has to be worth it. The terminal's model picker overrides all of this.
5. **Advance** (`engine.py`). OSIRIS may look at the project by itself (read-only, see below), then
   hands the terminal at most one command. Remaining steps are kept; "continue" takes the next one.

## What OSIRIS can and cannot do

| | |
|---|---|
| Runs by itself | `git status`, `git diff`, `ls`, or `cat`, `head`, `grep` on a named file. Only inside the pane's git repository, never in the home directory, and never a secret file. Each has a receipt in the execution journal. |
| Hands to the terminal | One command a turn. The terminal shows it and waits for you. |
| Shows but does not hand over | Deleting, `sudo`, force-push, `reset --hard`, reading credentials, piping a download into a shell, inline interpreter code. |
| Asks first | Requests the risk rules call HIGH, such as pushing or deleting. CRITICAL requests are refused. |

The wait in the second row is the terminal's. **Keep `agentPane.yoloMode` false**: it removes it.

Every model call is in the task ledger. `~/.osiris/logs/terminal-agent.log` records the kind of each turn
and its timing, never its text.

## Settings

In the terminal's `settings.json`:

```json
"acpAgent": "custom:wsl",
"acpCustomCommand": "wsl.exe -d Ubuntu --cd / -e /home/<you>/.local/bin/osiris-terminal-agent",
"autoFixEnabled": true,
"agentPane.yoloMode": false
```

`acpAgent` must be `custom:<name>`. Plain `custom` makes the terminal run a program of that name.

`~/.local/bin/osiris-terminal-agent` runs a pinned export of a commit, so editing a checkout does not
change the agent under a running terminal:

```sh
sha=$(git rev-parse --short HEAD); dest=~/.local/share/osiris/terminal
mkdir -p $dest/$sha && git archive HEAD | tar -x -C $dest/$sha && ln -sfn $sha $dest/current
```

## Measuring models

```sh
python -m osiris_cli.acp.terminal --check          # which model each kind of turn would use
python -m osiris_cli.acp.terminal --explain "fix it"  # how a request is read
python -m osiris_cli.acp.terminal.bench --show     # measure every installed model (a few minutes)
```

The bench runs whole turns in a scratch repository with the terminal's tools replaced by a recorder.
Its prompts were tuned on the same cases, so its scores rank models; they do not say how often
OSIRIS is right in use. Run it again after installing a model.
