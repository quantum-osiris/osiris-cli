"""OSIRIS as the agent behind Microsoft Intelligent Terminal.

The terminal's agent pane speaks ACP to ``python -m osiris_cli.acp.terminal``. Each prompt goes
through four steps, and code decides everything except the wording of an answer or command:

1. ``context``  -- read the terminal's prompt: the operator's words, the pane's shell and cwd, and
   its output (untrusted). Nothing in the output is treated as a request.
2. ``intent``   -- deduce what the operator wants and enhance it into a grounded brief, keeping
   their words verbatim. Clear cases (typos, literal commands, "continue") need no model.
3. ``routing``  -- pick the local model: capability, measured results, and whether it is already
   loaded, because loading one takes far longer than answering does.
4. ``engine``   -- run the turn: read-only inspection by itself, at most one command handed to the
   terminal (which always asks before running it), and the remaining steps kept for "continue".

Nothing here runs a command that changes anything, and nothing leaves the machine.
"""
