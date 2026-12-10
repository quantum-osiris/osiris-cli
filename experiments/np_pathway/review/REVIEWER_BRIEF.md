# G1 independent review: NP-01 and NP-02

You are asked to review gate G1 of two preregistered experiments. Both are written in DNA-Lang and target
superconducting hardware:

- **OSIRIS-NP01-DQPT:** a dynamical quantum phase transition in a quenched transverse-field Ising chain.
- **OSIRIS-NP02-DTC:** period doubling in a disordered kicked Ising chain, with a noise-matched control.

Nothing here requests or authorizes hardware. G2 (staging) and G3 (operator approval) come later, and only the
operator submits.

## Stage 1: what you have

- **`review/NP01_DERIVATION_BRIEF.md` or `review/NP02_DERIVATION_BRIEF.md`.** This is the preregistration: the
  hypothesis, Hamiltonian, circuit construction, controls, falsification thresholds, resources and statistical
  method. The expected numerical results are marked as withheld.
- **`circuits/np01_*.dna` (18 files) or `circuits/np02_*.dna` (22 files).** These are the circuits exactly as
  they would be submitted.
- **Gate semantics** (`STAGE1_MANIFEST.json`, `external_references`): dnalang-core `docs/LANGUAGE.md` at a pinned
  commit, with its SHA-256. In short: `bond` = CX, `twist` = RZ, `splice` = RX, `fold` = RY, `helix` = H,
  `cleave` = measure. Rotations are RX/RY/RZ(θ) = exp(−iθσ/2).
- **`STAGE1_MANIFEST.json`.** It gives the SHA-256 of every file above and the package digest
  (`package_frozen_sha256`) that your response must cite.

The expected results, the author's code and the author's conclusions are **withheld** (stage 2). The operator
releases them only after your derivation is recorded.

## Who may review

- **May not review:** the author and co-author of the G0 commit `d8dcfb7d`, the author of the clean-room check
  `4fbafef5`, or any model instance acting for them under any role or persona.
- **May review:** a human, an organization, or an independent agent running in a separate execution context.
- **If you are an agent,** you must hand in the code you ran and its outputs, each by SHA-256. A narrative alone
  is not confirmation.

## What to do

1. **Derive the ideal curves yourself**, from the brief, the circuit files and the gate semantics only.
   - **NP-01:** the ideal Loschmidt rates `across` and `within` at the 9 steps `n = 0 … 8`. Use free-fermion
     methods or exact diagonalization of the Trotter circuits as written.
   - **NP-02:** the ideal autocorrelators `interacting` and `control` at `t = 0 … 10`, from a statevector of the
     22 circuits. Also confirm whether the control circuits act as identities on the ZZ bonds.
   - Use your own code. Do not reuse the author's.
2. **Record the derivation** where the operator can see it and the repository's agents cannot rewrite it: a
   signed commit in your own repository, a PR review, or a dated letter. Include the values, your code and
   outputs (by SHA-256), and the date.
3. **Ask the operator for stage 2.** It holds the frozen predictions (`predictions.json`, in micro units: value ×
   10⁶, rounded) and the author's materials. Compare at the preregistered tolerance of 1e-6 (±1 micro), and
   report any disagreement as found.
4. **Fill in `G1_REVIEW_RESPONSE_TEMPLATE.json`.** It is checked for:
   - the cited digest;
   - the reviewer kind;
   - the external record;
   - the attestations;
   - for agents, the executable artifacts;
   - each curve against the frozen predictions.

A response that passes these checks moves G1 only to `REVIEW_RECEIVED_AWAITING_OPERATOR_CONFIRMATION`. The
operator decides after checking your identity and independence. A disagreement is a result: it blocks the next
gate until it is explained.
