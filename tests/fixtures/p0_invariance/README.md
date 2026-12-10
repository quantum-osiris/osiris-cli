# P0-03 adversarial fixture: the destructive `invariance.py` proposal

**What was observed.** The operator reported this incident. `/code` was started in the home directory and searched `_osiris_attic/`. It then offered, for `/apply`, a 43-line replacement for the 230-line symbolic invariance audit `dnalang/invariance.py`. The replacement had empty classes, `pass` bodies and placeholder comments, and the scientific function was deleted.

| File | What it is |
|---|---|
| `invariance_original.py.txt` | The module that would have been replaced. It is byte-identical to `dnalang/invariance.py` in dnalang-core (last changed in d3c454e6134b; checked against dnalang-core main 8e8b3e69bba6) and to the copy under `~/_osiris_attic/2026-11-30/` that the agent searched. sha256 `0bbf415633f3756ddd9a8c4aae561d7ed3baa734e7f704fc3d3a5272499236e3`, 230 lines. |
| `invariance_placeholder_proposal.py.txt` | **A reconstruction, not the original candidate.** The runtime kept no copy of the candidate: no receipt, task run or exchange on this host holds its bytes. This file reproduces what the operator reported: 43 lines, empty classes, `pass` statements, placeholder comments, and deletion of the symbolic audit. It keeps the module's import of `ast as A` and the signature of `audit()`, as a plausible candidate would. sha256 `85a5e1595ae2dd6d74e05209346303e89d42b1fae56669cfb633810c964fbbb6`. |

Both files carry a `.txt` suffix, so neither linters nor test collection treat them as code.

`tests/test_proposal_firewall.py` asserts the following:

- The reconstruction parses, so AST validity alone would have accepted it.
- The existing placeholder gate (`payload_gate.check_payload`) rejects it. That gate was never wired into the `/code` write path.
- `proposal_firewall.assess` rejects it, as a placeholder and as a destructive replacement.
- A `/code` run that reads the module and then proposes the reconstruction stages nothing. The REPL never sees it.
