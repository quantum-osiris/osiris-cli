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
4. **Route** (`routing.py`). `OSIRIS_TERMINAL_MODEL`, if set and installed, takes every turn. Otherwise the best
   model measured on this machine does, and another takes a kind of turn only where its confidence interval is clear
   of the first one's. Before any measurement, the evidence router's ranking is used. Loading a model takes 30-70 s
   against 1-3 s to answer, so swapping has to be worth it. The terminal's model picker overrides all of this.
5. **Advance** (`engine.py`). OSIRIS may look at the project by itself (read-only, see below), then
   hands the terminal at most one command. Remaining steps are kept; "continue" takes the next one.

## Quantum circuits

Ask for a circuit ("make a 5-qubit GHZ state", "check bell.dna", "make a qubit that reads 1 a quarter of the
time") and the language model is only the drafter (`organism.py`):

1. Common circuits come from a gene library in code, with no model: Bell, GHZ, W, uniform superposition, QFT,
   Bernstein-Vazirani, Grover (2 or 3 qubits), Hahn echo, Ramsey and staggered XY4.
2. For anything else a model lists the steps and the outcome it is aiming for. Code writes the DNA-Lang, so a
   model cannot invent syntax. (Asked for source instead, the same model got 1 of 12 circuits right.)
3. The canonical compiler (dnalang-core) accepts or rejects it, and OSIRIS simulates it exactly, without noise, up
   to 10 qubits. If the two disagree with the stated outcome, the model gets one more try. After that, a request for
   an outcome is built exactly from that outcome, and a request that names steps keeps them, with a warning.
4. The pane shows the source, what it measures and its LCID. The organism is saved in `~/.osiris/organisms`, and
   the command to run it in dnalang's simulator is handed to the terminal.

A .dna file that does not compile is repaired in a copy; yours is not changed. Nothing is submitted to hardware
from the terminal.

Quantum questions are answered from `quantum_reference.md`, a sheet of facts that models get wrong from memory. The
tests check the ones that can be calculated. Answers about OSIRIS or quantum work also get DNA-Lang's documentation and
the reference notes of installed OSIRIS skills (`~/.agents/skills/osiris-*`), and the claims register's verdict is
added by code (`grounding.py`).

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

## A quantum-trained model

The default is a 7B model with the reference sheet. `qiskit-coder:14b` is a smaller build of IBM's Qwen2.5-Coder-14B-Qiskit (Apache-2.0), trained to write quantum circuits:

```sh
ollama pull hf.co/DevQuasar/Qiskit.Qwen2.5-Coder-14B-Qiskit-GGUF:Q3_K_M
ollama cp hf.co/DevQuasar/Qiskit.Qwen2.5-Coder-14B-Qiskit-GGUF:Q3_K_M qiskit-coder:14b
```

To use it for every turn, set `OSIRIS_TERMINAL_MODEL=qiskit-coder:14b` in the launcher, or choose it in the terminal's
model picker. Without the reference sheet it was better at quantum work (49 of 60 cases against 45) and worse at shell
work (44 of 54 against 49). It has not been measured with the sheet. It uses 8.7 GB of GPU memory, and here it also held
7 GB of WSL's 10 GB of memory, which made the machine run short.

## Measuring models

```sh
python -m osiris_cli.acp.terminal --check          # which model each kind of turn would use
python -m osiris_cli.acp.terminal --explain "fix it"  # how a request is read
python -m osiris_cli.acp.terminal.bench --show     # measure every installed model (a few minutes)
```

The bench runs whole turns in a scratch repository with the terminal's tools replaced by a recorder.
Its prompts and reference sheet were tuned on the same cases, so its scores rank models; they do not say how often
OSIRIS is right in use. Run it again after installing a model.
