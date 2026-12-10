# G1 review: operator handoff (not part of what the reviewer receives)

**State (2026-12-09):** G1 is `BLOCKED` for NP-01 and NP-02, with reason `INDEPENDENT_REVIEW_UNAVAILABLE`.

The only G1 evidence is `../g1_clean_room.json`. It is a numerical self-check written by the same agent that wrote
G0, classified CLASSICAL_REFERENCE, so it is not a review.

The packages are frozen: `NP01_G1_REVIEW_PACKAGE.json` and `NP02_G1_REVIEW_PACKAGE.json`. The reviewer sees only
stage 1. Stage 2 (the expected results, the author's code and checks) stays withheld until the reviewer's
derivation is recorded outside this repository's agents.

## Proposed reviewer: Antigravity (`agy`), not instantiated

The Antigravity CLI is installed on Node Beta. The S117-R1 directive names it as the preferred reviewer. This
session has **not** started it: an assignment stays proposed until the operator instantiates the agent and it
accepts the work. Never point the reviewer at this repository, because the repository holds stage 2.

1. Export stage 1 to an empty directory outside the repository:

   ```
   python experiments/np_pathway/review/g1_review_packages.py --export-stage1 NP-01 <empty dir outside the repo>
   ```

2. Start the reviewer in that directory only, sandboxed, with permission prompts left on. For example, from
   inside the export directory:

   ```
   agy --sandbox --mode accept-edits -i "Read REVIEWER_BRIEF.md and follow it."
   ```

   Do not pass `--dangerously-skip-permissions`, and do not `--add-dir` this repository.
3. When the reviewer's derivation is recorded (an external record with code and outputs by hash), release
   stage 2: the files listed under `stage2_withheld_until_derivation_recorded`, which are verified by their
   hashes.
4. Check the response:

   ```python
   g1_state(package, response)
   ```

   A valid response reaches only `REVIEW_RECEIVED_AWAITING_OPERATOR_CONFIRMATION`. You decide G1 after checking
   the reviewer's identity, its independence (a separate execution context, not a role or persona change), and
   the external record.

A human or organization reviewer follows the same steps, starting from the exported bundle.
